"""Tests for the camera screens' live football scores (sentinel/engine/sports.py)."""

import _test_env  # noqa: F401  (isolates the event log)

import json
import time
import unittest

from sentinel.engine.sports import FINAL_SHOW_S, Scores, parse_teams


def event(eid, away, home, state, scores=(0, 0), start=None, detail="", possession=None):
    start = time.time() - 3600 if start is None else start
    teams = {"away": away, "home": home}
    return {"id": eid, "date": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(start)),
            "competitions": [{
                "competitors": [{"homeAway": side, "id": abbr + "-id", "score": str(scores[i]),
                                 "team": {"abbreviation": abbr, "shortDisplayName": abbr.title() + "s", "color": "ff8800"}}
                                for i, (side, abbr) in enumerate(teams.items())],
                "status": {"type": {"state": state, "shortDetail": detail}},
                "situation": {"possession": possession + "-id"} if possession else {}}]}


class FakeBoard:
    def __init__(self, *events):
        self.events, self.calls = list(events), 0

    def __call__(self):
        self.calls += 1
        return json.dumps({"events": self.events}).encode()


class TestTeams(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_teams(" cle, GB;cle "), ["CLE", "GB"])
        self.assertEqual(parse_teams(""), [])
        for bad in ("Cleveland Browns!", "<b>", "A"):
            with self.assertRaises(ValueError):
                parse_teams(bad)

    def test_setting_is_checked_and_tidied(self):
        from sentinel.engine.admin import SETTINGS_SCHEMA
        self.assertEqual(SETTINGS_SCHEMA["sports_teams"]("gb cle"), "GB, CLE")


class TestScores(unittest.TestCase):
    def setUp(self):
        now = time.time()
        self.board = FakeBoard(
            event("1", "CIN", "CLE", "in", (7, 14), detail="4:22 - 1st", possession="CLE"),
            event("2", "GB", "NO", "pre", start=now + 20 * 60),
            event("3", "DAL", "NYG", "in", (3, 0)),  # nobody we follow
            event("4", "PIT", "BAL", "pre", start=now + 3 * 3600))
        self.settings = {"sports_teams": "CLE, GB, BAL"}
        self.scores = Scores(self.settings, fetch=self.board)

    def test_off_without_teams(self):
        self.settings["sports_teams"] = ""
        self.assertEqual(self.scores.current(), {"configured": False, "games": []})
        time.sleep(0.05)
        self.assertEqual(self.board.calls, 0)  # nothing fetched

    def test_shows_followed_games_on_or_about_to_start(self):
        self.scores.refresh()
        games = self.scores.current()["games"]
        self.assertEqual([g["id"] for g in games], ["1", "2"])  # BAL starts in 3 h: not yet
        cle = games[0]
        self.assertEqual((cle["away"]["abbr"], cle["away"]["score"], cle["home"]["score"]), ("CIN", "7", "14"))
        self.assertEqual((cle["possession"], cle["detail"], cle["home"]["color"]), ("CLE", "4:22 - 1st", "ff8800"))

    def test_refreshes_often_only_while_a_game_is_on(self):
        self.scores.refresh()
        now = time.time()
        self.scores.current(now + 10)
        self.assertEqual(self.board.calls, 1)  # fresh
        self.scores.current(now + 35)
        time.sleep(0.1)
        self.assertEqual(self.board.calls, 2)  # a game is on: every 30 s
        self.board.events = [event("4", "PIT", "BAL", "pre", start=now + 3 * 3600)]
        self.scores.refresh()
        self.scores.current(time.time() + 35)
        time.sleep(0.1)
        self.assertEqual(self.board.calls, 3)  # nothing on: every 10 minutes

    def test_final_stays_a_while(self):
        self.board.events = [event("1", "CIN", "CLE", "post", (21, 24), detail="Final")]
        self.scores.refresh()
        now = time.time()
        self.assertEqual([g["detail"] for g in self.scores.current(now)["games"]], ["Final"])
        self.assertEqual(self.scores.current(now + FINAL_SHOW_S + 60)["games"], [])

    def test_bad_answer_keeps_the_last_scores(self):
        self.scores.refresh()
        self.board.events = [{"id": "x"}]  # malformed event: skipped
        self.scores._fetch = lambda: b"not json"
        self.scores.refresh()
        self.assertEqual(len(self.scores.current()["games"]), 2)


if __name__ == "__main__":
    unittest.main()

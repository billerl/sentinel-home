"""Tests for the football screen's data (sentinel/engine/football.py): made-up games in ESPN's shape."""

import _test_env  # noqa: F401  (isolates the event log)

import os
import tempfile
import time
import unittest

from sentinel.engine.football import (SCOREBOARD, SHOW_WORDS, SUMMARY, Football, both_from_words, parse_teams, play_kind,
                                      team_from_words)

NOW = 1_800_000_000.0


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))


def competitor(side, abbr, tid, score=0, color="ff8800"):
    return {"homeAway": side, "id": tid, "score": str(score), "record": [{"summary": "5-8"}],
            "team": {"id": tid, "abbreviation": abbr, "shortDisplayName": abbr.title() + "s", "location": "Town",
                     "color": color, "alternateColor": "ffffff"}}


def event(eid, away, home, state, start=NOW - 3600, situation=None):
    comp = {"id": eid, "competitors": [competitor("away", away, "1"), competitor("home", home, "2")],
            "status": {"type": {"state": state, "shortDetail": "Q2 4:00" if state == "in" else "Final"},
                       "displayClock": "3:58", "period": 2},
            "venue": {"fullName": "Big Field"}, "broadcasts": [{"names": ["CBS"]}]}
    if situation:
        comp["situation"] = situation
    return {"id": eid, "date": iso(start), "competitions": [comp]}


def spot(team, ytez, down=1, dist=10):
    return {"team": {"id": team}, "yardsToEndzone": ytez, "down": down, "distance": dist,
            "shortDownDistanceText": "%d & %d" % (down, dist), "possessionText": "SPOT"}


def play(pid, kind, text, team, ytez0, ytez1, yards, away=0, home=0, **kw):
    p = {"id": pid, "type": {"text": kind}, "text": text, "statYardage": yards, "start": spot(team, ytez0),
         "end": spot(team, ytez1, kw.pop("down", 2), kw.pop("dist", 10 - max(0, yards))),
         "awayScore": away, "homeScore": home, "period": {"number": 1}, "clock": {"displayValue": "10:00"}}
    p.update(kw)
    return p


def summary(state="post"):
    """Away team (id 1, attacking right) drives 75 yards: a run, a scramble, a pass, then a touchdown."""
    drive = {"id": "d1", "team": {"id": "1"}, "description": "4 plays, 75 yds", "displayResult": "Touchdown",
             "plays": [play("p1", "Rush", "(Shotgun) A.Runner up the middle to X 70 for 5 yards", "1", 75, 70, 5),
                       play("p2", "Rush", "B.Quarter scrambles right end to X 62 for 8 yards", "1", 70, 62, 8),
                       play("p3", "Pass Reception", "B.Quarter pass short left to C.Catcher for 22 yards", "1", 62, 40, 22),
                       play("p4", "Passing Touchdown", "B.Quarter pass deep right to C.Catcher for 40 yards, TOUCHDOWN",
                            "1", 40, 0, 40, away=6, scoringPlay=True)]}
    return {"header": {"competitions": [{"id": "900", "status": {"type": {"state": state, "shortDetail": "Final"}},
                                         "competitors": [competitor("away", "CLE", "1"), competitor("home", "NYG", "2")]}]},
            "drives": {"previous": [drive]},
            "winprobability": [{"playId": "p2", "homeWinPercentage": 0.4}]}


class FakeESPN:
    def __init__(self, events, summaries=None):
        self.events, self.summaries, self.calls, self.fail = events, summaries or {}, [], False

    def __call__(self, url):
        self.calls.append(url)
        if self.fail:
            raise OSError("down")
        if url == SCOREBOARD:
            return {"events": self.events}
        for eid, s in self.summaries.items():
            if url == SUMMARY.format(eid):
                return s
        raise ValueError("unknown " + url)


def make(events, summaries=None, teams="CLE, GB", clock=lambda: NOW):
    fake = FakeESPN(events, summaries)
    return Football(lambda: teams, get_json=fake, clock=clock), fake


class TestWords(unittest.TestCase):
    def test_teams(self):
        self.assertEqual(parse_teams("cle, Packers; niners cle xyz"), ["CLE", "GB", "SF"])
        self.assertEqual(parse_teams(["gb", ""]), ["GB"])
        self.assertEqual(parse_teams(None), [])

    def test_voice(self):
        self.assertEqual(team_from_words("the Packers game"), "GB")
        self.assertEqual(team_from_words("browns score"), "CLE")
        self.assertEqual(team_from_words("the football game"), "")
        self.assertEqual(team_from_words("the front door"), "")
        # what "show the Browns game on the TV" leaves for the TV page lookup
        for words in ("browns game", "the game", "football", "packers score", "nfl"):
            self.assertTrue(SHOW_WORDS.match(words), words)
        for words in ("front door", "dice game", "planes", "the weather"):
            self.assertFalse(SHOW_WORDS.match(words), words)
        # "show both games on the TV": side by side
        for words in ("both games", "both football games", "both the nfl games", "the two games", "split screen"):
            self.assertTrue(both_from_words(words), words)
            self.assertEqual(team_from_words(words), "", words)
        for words in ("browns game", "the game", "football"):
            self.assertFalse(both_from_words(words), words)

    def test_kinds(self):
        k = lambda t, text="", **kw: play_kind(dict({"type": {"text": t}, "text": text}, **kw))
        self.assertEqual(k("Rush", "A.Runner left end for 3 yards"), "run")
        self.assertEqual(k("Rush", "B.Quarter scrambles up the middle for 5 yards"), "scramble")
        self.assertEqual(k("Pass Reception"), "pass")
        self.assertEqual(k("Pass Incompletion"), "incomplete")
        self.assertEqual(k("Sack"), "sack")
        self.assertEqual(k("Passing Touchdown"), "touchdown")
        self.assertEqual(k("Pass Interception Return"), "interception")
        self.assertEqual(k("Fumble Recovery (Opponent)"), "fumble")
        self.assertEqual(k("Field Goal Good"), "field_goal")
        self.assertEqual(k("Field Goal Missed"), "field_goal_missed")
        self.assertEqual(k("Punt"), "punt")
        self.assertEqual(k("Kickoff"), "kickoff")
        self.assertEqual(k("Penalty"), "penalty")
        self.assertEqual(k("Timeout"), "timeout")
        self.assertEqual(k("End Period"), "break")
        self.assertEqual(k("Two-minute warning"), "break")
        self.assertEqual(k("Something New"), "other")


class TestPick(unittest.TestCase):
    def test_live_game_first_in_settings_order(self):
        fb, _ = make([event("1", "MIA", "GB", "in"), event("2", "CLE", "NYG", "in")], {"2": summary("in"),
                                                                                        "1": summary("in")})
        v = fb.view()
        self.assertEqual(v["event"], "900")  # (the summary's own id)
        self.assertEqual([o["event"] for o in v["others"]], ["1"])  # the Packers' game in the corner

    def test_pregame(self):
        fb, fake = make([event("5", "CLE", "NYG", "pre", start=NOW + 7200)])
        v = fb.view()
        self.assertEqual(v["state"], "pre")
        self.assertEqual((v["away"]["abbr"], v["home"]["abbr"], v["venue"], v["tv"]), ("CLE", "NYG", "Big Field", "CBS"))
        self.assertEqual(v["away"]["color"], "#ff8800")
        self.assertEqual(fake.calls, [SCOREBOARD])  # (no play-by-play needed before kickoff)

    def test_asked_team_and_no_game(self):
        fb, _ = make([event("5", "CLE", "NYG", "pre"), event("6", "MIA", "GB", "pre", start=NOW + 60)])
        self.assertEqual(fb.view(team="packers")["home"]["abbr"], "GB")
        fb, _ = make([event("7", "DAL", "PHI", "in")])
        self.assertEqual(fb.view()["state"], "none")

    def test_other_game_before_kickoff_listed(self):
        # both teams' games still to come: the other one is in the corner (to switch to), with its kickoff time
        fb, _ = make([event("5", "CLE", "NYG", "pre", start=NOW + 7200), event("6", "MIA", "GB", "pre", start=NOW + 7200),
                      event("7", "DAL", "PHI", "pre", start=NOW + 7200)])
        v = fb.view()
        self.assertEqual((v["event"], v["start"]), ("5", iso(NOW + 7200)))
        self.assertEqual([(o["event"], o["state"], o["start"]) for o in v["others"]], [("6", "pre", iso(NOW + 7200))])
        self.assertEqual(fb.view(team="GB")["others"][0]["event"], "5")

    def test_old_final_not_preferred_over_next_game(self):
        fb, _ = make([event("8", "CLE", "NYG", "post", start=NOW - 3 * 86400),
                      event("9", "GB", "CLE", "pre", start=NOW + 86400)])
        self.assertEqual(fb.view()["event"], "9")


class TestPlays(unittest.TestCase):
    def setUp(self):
        self.fb, self.fake = make([], {"900": summary()})

    def test_replay_steps(self):
        v = self.fb.view(event="900", step=1)
        self.assertEqual((v["state"], v["detail"], v["step"], v["steps"]), ("in", "", 1, 4))
        last = v["last"]
        self.assertEqual((last["kind"], last["from"], last["to"], last["side"], last["team"]), ("scramble", 30, 38, "right", "away"))
        self.assertEqual(v["ball"], 38)
        self.assertEqual(v["first_down"], 40)  # 2nd & 2 at the 38 going right
        self.assertEqual(v["win_home"], 0.4)
        self.assertEqual(v["drive"]["description"], "2 plays, 13 yds")
        self.assertEqual(v["drive"]["result"], "")
        self.assertTrue(v["replay"])

    def test_shotgun_dropped_and_touchdown(self):
        self.assertEqual(self.fb.view(event="900", step=0)["last"]["text"][:8], "A.Runner")
        v = self.fb.view(event="900")
        self.assertEqual(v["state"], "post")
        self.assertEqual((v["last"]["kind"], v["last"]["to"], v["away"]["score"]), ("touchdown", 100, 6))
        self.assertEqual((v["drive"]["description"], v["drive"]["result"]), ("4 plays, 75 yds", "Touchdown"))
        self.assertEqual(len(v["scoring"]), 1)

    def test_home_team_attacks_left(self):
        s = summary()
        for p in s["drives"]["previous"][0]["plays"]:
            p["start"]["team"]["id"] = p["end"]["team"]["id"] = "2"
        s["drives"]["previous"][0]["team"]["id"] = "2"
        v = self.fb._from_summary(s, 1)
        self.assertEqual((v["possession"], v["ball"], v["first_down"]), ("home", 62, 60))

    def test_live_overrides(self):
        sit = {"homeTimeouts": 2, "awayTimeouts": 3, "shortDownDistanceText": "3rd & 1", "possessionText": "NYG 12",
               "isRedZone": True}
        fb, _ = make([event("900", "CLE", "NYG", "in", situation=sit)], {"900": summary("in")})
        v = fb.view()
        self.assertEqual((v["clock"], v["period"], v["down_text"], v["red_zone"]), ("3:58", 2, "3rd & 1", True))
        self.assertEqual((v["away"]["timeouts"], v["home"]["timeouts"]), (3, 2))

    def test_cache_and_stale(self):
        t = [NOW]
        fb, fake = make([event("5", "CLE", "NYG", "pre")], clock=lambda: t[0])
        fb.view(); fb.view()
        self.assertEqual(len(fake.calls), 1)
        t[0] += 400
        fake.fail = True
        self.assertEqual(fb.view()["state"], "pre")  # (ESPN down: the copy from 400 s ago will do)
        t[0] += 2000
        with self.assertRaises(OSError):
            fb.view()


class TestFreshness(unittest.TestCase):
    def test_kickoff_watched_closely(self):
        # hours before kickoff the scoreboard is fetched every few minutes; in the last 15 minutes every few seconds
        t = [NOW]
        fb, fake = make([event("5", "CLE", "NYG", "pre", start=NOW + 3 * 3600)], clock=lambda: t[0])
        fb.view(); t[0] += 30; fb.view()
        self.assertEqual(len(fake.calls), 1)
        fb, fake = make([event("5", "CLE", "NYG", "pre", start=NOW + 600)], clock=lambda: t[0])
        t[0] = NOW
        fb.view(); t[0] += 6; fb.view()
        self.assertEqual(len(fake.calls), 2)

    def test_compressed_download(self):
        import gzip
        import json
        from unittest import mock

        class Answer:
            headers = {"Content-Encoding": "gzip"}

            def read(self, n):
                return gzip.compress(json.dumps({"ok": 1}).encode())

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("urllib.request.urlopen", return_value=Answer()) as op:
            self.assertEqual(Football._http_json(SCOREBOARD), {"ok": 1})
        self.assertEqual(op.call_args[0][0].get_header("Accept-encoding"), "gzip")


class TestHelmets(unittest.TestCase):
    def test_files(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "gb_left.png"), "wb").close()
            fb = Football(lambda: "", get_json=lambda u: {}, helmet_dir=d)
            self.assertEqual(fb.helmet("GB", True), os.path.join(d, "gb_left.png"))
            self.assertIsNone(fb.helmet("GB", False))
            self.assertIsNone(fb.helmet("../x", True))
            self.assertIsNone(Football(lambda: "").helmet("GB", True))

    def test_relative_folder_gives_full_path(self):
        # Flask's send_file reads a relative path from the web package's folder: the engine's folder is relative
        with tempfile.TemporaryDirectory(dir=".") as d:
            open(os.path.join(d, "gb.png"), "wb").close()
            path = Football(lambda: "", get_json=lambda u: {}, helmet_dir=os.path.basename(d)).helmet("GB", False)
            self.assertTrue(os.path.isabs(path), path)
            self.assertEqual(path, os.path.abspath(os.path.join(d, "gb.png")))


if __name__ == "__main__":
    unittest.main()

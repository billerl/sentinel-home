"""NFL games on a TV or projector ("show the game"): ESPN's free scoreboard and play-by-play for the teams in
settings ``football_teams``, turned into one view the /football page draws (score, clock, where the ball is, the last
play and what kind it was, the drive so far, the chance to win).

ESPN's site API is unofficial and needs no key. It is only asked while a screen is open (the page polls
/api/football) and answers are cached, so several TVs share one fetch. Field positions are yards from the AWAY team's
goal line: the away team defends the left end zone and attacks to the right, the home team the other way, the way
the page draws it ("away @ home", away on the left).
"""

import gzip
import json
import os
import re
import threading
import time
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/summary?event={}"
USER_AGENT = "sentinel-home"  # (generic, like sports.py: nothing about this install)
LIVE_TTL = 3.0  # a game being played: a new play every ~40 s, shown within seconds (ESPN's own cache: ~1-7 s)
SCOREBOARD_LIVE_TTL = 5.0  # the clock, score and timeouts while a followed game is on (or about to kick off)
KICKOFF_WATCH = 15 * 60  # from this long before a followed game's kickoff, watch for it starting as if live
IDLE_TTL = 300.0  # nothing live: kickoff times and finals barely change
FINAL_TTL = 3600.0
STALE_OK = 900.0  # ESPN unreachable: an older answer is still better than nothing for this long
RECENT_FINAL = 36 * 3600  # a finished game stays on the screen until the next day

# Team nicknames by ESPN's abbreviation, for "show the Packers game" (and the page's pre-game names)
NICKNAMES = {
    "ARI": "Cardinals", "ATL": "Falcons", "BAL": "Ravens", "BUF": "Bills", "CAR": "Panthers", "CHI": "Bears",
    "CIN": "Bengals", "CLE": "Browns", "DAL": "Cowboys", "DEN": "Broncos", "DET": "Lions", "GB": "Packers",
    "HOU": "Texans", "IND": "Colts", "JAX": "Jaguars", "KC": "Chiefs", "LV": "Raiders", "LAC": "Chargers",
    "LAR": "Rams", "MIA": "Dolphins", "MIN": "Vikings", "NE": "Patriots", "NO": "Saints", "NYG": "Giants",
    "NYJ": "Jets", "PHI": "Eagles", "PIT": "Steelers", "SF": "49ers", "SEA": "Seahawks", "TB": "Buccaneers",
    "TEN": "Titans", "WSH": "Commanders",
}
_ALIASES = {"niners": "SF", "bucs": "TB", "pack": "GB", "commies": "WSH", "pats": "NE", "jags": "JAX", "skins": "WSH"}

_TEAM = "|".join(sorted({n.lower() for n in NICKNAMES.values()} | set(_ALIASES), key=len, reverse=True))
# "the football game", "the Browns game", "the score", "the NFL", "the game tracker" (what to show on a TV);
# "both games" = the split screen (two followed teams' games side by side)
SHOW_WORDS = re.compile(r"^(?:the\s+)?(?:(?P<team>" + _TEAM + r")(?:'s)?\s+(?:game|score|football)|football(?:\s+game|"
                        r"\s+score|\s+scores)?|nfl(?:\s+game)?|game|game\s+tracker|football\s+tracker|field\s+tracker|"
                        r"(?P<both>both(?:\s+(?:the\s+)?(?:football|nfl))?\s+games|(?:the\s+)?two\s+(?:football\s+)?games|"
                        r"football\s+games|games\s+side\s+by\s+side|split\s+screen))$",
                        re.IGNORECASE)


def both_from_words(words: str) -> bool:
    """'both games' / 'the two football games' / 'split screen': the two games side by side."""
    m = SHOW_WORDS.match(words.strip())
    return bool(m and m.group("both"))


def team_from_words(words: str) -> str:
    """'the Packers game' -> 'GB' ('' when no team is named)."""
    m = SHOW_WORDS.match(words.strip())
    name = (m.group("team") or "").lower() if m else ""
    if not name:
        return ""
    return _ALIASES.get(name) or next((a for a, n in NICKNAMES.items() if n.lower() == name), "")


def parse_teams(value: Any) -> List[str]:
    """Settings ``football_teams`` ("CLE, GB", or a list): ESPN abbreviations, in the order given (the first is shown
    when two of them play at the same time)."""
    items = value if isinstance(value, list) else re.split(r"[\s,;/]+", str(value or ""))
    out: List[str] = []
    for item in items:
        word = str(item or "").strip().upper()
        word = _ALIASES.get(word.lower()) or next((a for a, n in NICKNAMES.items() if n.upper() == word), word)
        if word in NICKNAMES and word not in out:
            out.append(word)
    return out


def play_kind(play: Dict[str, Any]) -> str:
    """What sort of play this was, for its picture on the field: run, scramble, pass, incomplete, sack, touchdown,
    interception, fumble, field_goal, field_goal_missed, extra_point, punt, kickoff, penalty, timeout, break, other."""
    kind = str(((play.get("type") or {}).get("text")) or "").lower()
    text = str(play.get("text") or "").lower()
    if "touchdown" in kind or ("touchdown" in text and play.get("scoringPlay")):
        return "touchdown"
    if "interception" in kind or "intercepted" in text:
        return "interception"
    if "fumble" in kind:
        return "fumble"
    if "field goal" in kind:
        return "field_goal_missed" if "missed" in kind or "no good" in text or "blocked" in kind else "field_goal"
    if "extra point" in kind or "two-point" in kind or "two point" in kind:
        return "extra_point"
    if "safety" in kind:
        return "safety"
    if "kickoff" in kind:
        return "kickoff"
    if "punt" in kind:
        return "punt"
    if "sack" in kind:
        return "sack"
    if "penalty" in kind:
        return "penalty"
    if "incompletion" in kind or "pass incomplete" in text:
        return "incomplete"
    if "pass" in kind:
        return "pass"
    if "rush" in kind:
        return "scramble" if "scramble" in text else "run"
    if "timeout" in kind:
        return "timeout"
    if any(w in kind for w in ("end period", "end of half", "end of game", "two-minute", "end quarter", "coin toss")):
        return "break"
    return "other"


def _side(text: str) -> str:
    """'pass short left' / 'right tackle' / 'up the middle' -> left / right / middle ('' when not said)."""
    m = re.search(r"\b(left|right|middle)\b", text.lower())
    return m.group(1) if m else ""


def _num(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class Football:
    def __init__(self, teams: Callable[[], Any], get_json: Optional[Callable[[str], Any]] = None,
                 clock: Callable[[], float] = time.time, helmet_dir: str = "") -> None:
        self.teams = lambda: parse_teams(teams())
        # Pictures of the teams' helmets, <abbr>.png facing right and <abbr>_left.png facing left (an install's own,
        # not in the repo: team logos are trademarks). Without them the page draws a plain helmet in team colours.
        self.helmet_dir = helmet_dir
        self._get = get_json or self._http_json
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: Dict[str, Tuple[float, Any]] = {}
        self._live = False  # the last scoreboard had a followed game being played (fetch it more often)

    @staticmethod
    def _http_json(url: str) -> Any:
        # compressed: a game's summary is ~570 KB as plain JSON, ~55 KB gzipped (fetched every few seconds live)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                                   "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=8) as r:
            body = r.read(16 << 20)
            if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
            return json.loads(body)

    def _fetch(self, url: str, ttl: float) -> Any:
        now = self._clock()
        with self._lock:
            hit = self._cache.get(url)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
        try:
            data = self._get(url)
        except (OSError, ValueError):
            if hit is not None and now - hit[0] < STALE_OK:
                return hit[1]
            raise
        with self._lock:
            self._cache[url] = (now, data)
            if len(self._cache) > 40:  # (replays of old games ask for their own summaries)
                for old in sorted(self._cache, key=lambda k: self._cache[k][0])[:10]:
                    self._cache.pop(old, None)
        return data

    # ------------------------------------------------------------ choosing the game
    def _games(self) -> List[Dict[str, Any]]:
        data = self._fetch(SCOREBOARD, SCOREBOARD_LIVE_TTL if self._live else IDLE_TTL) or {}
        games = [g for g in (self._brief(e) for e in data.get("events") or []) if g]
        now, mine = self._clock(), set(self.teams())
        self._live = any(set(g["abbrs"]) & mine and (g["state"] == "in" or g["state"] == "pre" and
                                                        (_when(g["date"]) or now + 1e9) - now < KICKOFF_WATCH)
                         for g in games)  # (a game about to start: notice the kickoff within seconds, not minutes)
        return games

    @staticmethod
    def _brief(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        comp = (event.get("competitions") or [{}])[0]
        teams = {c.get("homeAway"): c for c in comp.get("competitors") or []}
        if "home" not in teams or "away" not in teams:
            return None
        status = (comp.get("status") or event.get("status") or {})
        return {"id": str(event.get("id") or ""), "date": event.get("date") or comp.get("date"),
                "state": ((status.get("type") or {}).get("state")) or "pre", "comp": comp,
                "detail": ((status.get("type") or {}).get("shortDetail")) or "",
                "abbrs": [teams["away"]["team"].get("abbreviation"), teams["home"]["team"].get("abbreviation")]}

    def _pick(self, games: List[Dict[str, Any]], team: str) -> Optional[Dict[str, Any]]:
        """The game to show: the asked-for team's, else a followed team's game being played (in settings order),
        else the next one to start, else the one that just finished."""
        followed = [team] if team else self.teams()
        mine = [g for g in games if set(g["abbrs"]) & set(followed)]
        rank = lambda g: min(followed.index(a) for a in g["abbrs"] if a in followed)
        live = sorted((g for g in mine if g["state"] == "in"), key=rank)
        if live:
            return live[0]
        now = self._clock()
        when = lambda g: _when(g["date"]) or 0.0
        done = sorted((g for g in mine if g["state"] == "post" and now - when(g) < RECENT_FINAL), key=when)
        if done:
            return done[-1]
        coming = sorted((g for g in mine if g["state"] == "pre"), key=lambda g: (when(g), rank(g)))
        if coming:
            return coming[0]
        return sorted(mine, key=when)[-1] if mine else None

    # ------------------------------------------------------------ the view
    def view(self, team: str = "", event: str = "", step: Optional[int] = None) -> Dict[str, Any]:
        """Everything the page draws, as plain JSON. ``event`` + ``step``: a replay of that game as it stood after
        its step-th play (for trying the screen out between games). Raises OSError/ValueError when ESPN can't be
        reached and nothing is cached."""
        team = parse_teams(team)[0] if parse_teams(team) else ""
        followed = self.teams()
        if event:
            summary = self._fetch(SUMMARY.format(re.sub(r"\D", "", event)), FINAL_TTL)
            out = self._from_summary(summary, step)
            out["replay"] = True
            out["others"] = []
            out["followed"] = followed
            return out
        games = self._games()
        game = self._pick(games, team)
        # the other followed games (small in the corner, tap to switch; side by side when played at the same time):
        # this week's still to come, being played, or finished since yesterday
        others = [self._mini(g) for g in games if g is not game and set(g["abbrs"]) & set(followed)
                  and (g["state"] in ("pre", "in") or g["state"] == "post" and self._clock() - (_when(g["date"]) or 0) < RECENT_FINAL)]
        if game is None:
            return {"state": "none", "followed": followed, "others": others, "next": None}
        if game["state"] == "pre":
            out = self._pregame(game)
        else:
            summary = self._fetch(SUMMARY.format(game["id"]), LIVE_TTL if game["state"] == "in" else FINAL_TTL)
            out = self._from_summary(summary, None)
            if game["state"] == "in":
                self._live_overrides(out, game["comp"])
        out["others"], out["followed"], out["replay"] = others, followed, False
        out.setdefault("start", game["date"])  # (the page splits the screen for games kicking off together)
        return out

    @staticmethod
    def _team(c: Dict[str, Any]) -> Dict[str, Any]:
        t = c.get("team") or {}
        abbr = t.get("abbreviation") or ""
        rec = c.get("record") or c.get("records") or []
        record = ""
        if isinstance(rec, list) and rec:
            record = (rec[0] or {}).get("summary") or (rec[0] or {}).get("displayValue") or ""
        return {"id": str(t.get("id") or c.get("id") or ""), "abbr": abbr,
                "name": t.get("shortDisplayName") or t.get("name") or NICKNAMES.get(abbr, abbr),
                "city": t.get("location") or "", "color": "#" + str(t.get("color") or "555555"),
                "alt": "#" + str(t.get("alternateColor") or "999999"), "score": _int(c.get("score")),
                "record": record, "timeouts": None}

    def _mini(self, g: Dict[str, Any]) -> Dict[str, Any]:
        teams = {c.get("homeAway"): self._team(c) for c in g["comp"].get("competitors") or []}
        return {"event": g["id"], "state": g["state"], "detail": g["detail"], "start": g["date"],
                "away": {k: teams["away"][k] for k in ("abbr", "score", "color")},
                "home": {k: teams["home"][k] for k in ("abbr", "score", "color")}}

    def _pregame(self, g: Dict[str, Any]) -> Dict[str, Any]:
        comp = g["comp"]
        teams = {c.get("homeAway"): self._team(c) for c in comp.get("competitors") or []}
        venue = (comp.get("venue") or {}).get("fullName") or ""
        tv = ", ".join(n for b in comp.get("broadcasts") or [] for n in b.get("names") or [])
        return {"state": "pre", "event": g["id"], "start": g["date"], "away": teams["away"], "home": teams["home"],
                "venue": venue, "tv": tv, "detail": g["detail"]}

    def _from_summary(self, summary: Dict[str, Any], step: Optional[int]) -> Dict[str, Any]:
        comp = ((summary.get("header") or {}).get("competitions") or [{}])[0]
        teams = {c.get("homeAway"): self._team(c) for c in comp.get("competitors") or []}
        away, home = teams.get("away"), teams.get("home")
        if not away or not home:
            raise ValueError("game without two teams")
        status = (comp.get("status") or {}).get("type") or {}
        drives_raw = (summary.get("drives") or {})
        drives = list(drives_raw.get("previous") or [])
        current = drives_raw.get("current")
        if isinstance(current, dict) and current.get("plays") and \
                not any(str(d.get("id")) == str(current.get("id")) for d in drives):
            drives.append(current)
        plays: List[Tuple[int, Dict[str, Any]]] = [(i, p) for i, d in enumerate(drives) for p in d.get("plays") or []]
        state = status.get("state") or "post"
        out: Dict[str, Any] = {"state": state, "event": str(comp.get("id") or ""), "away": away, "home": home,
                               "detail": status.get("shortDetail") or "", "steps": len(plays)}
        if not plays:
            out.update(ball=None, first_down=None, possession=None, last=None, drive=None, win_home=None,
                       period=None, clock="", down_text="")
            return out
        n = len(plays) - 1 if step is None else max(0, min(int(step), len(plays) - 1))
        if step is not None and n < len(plays) - 1:
            out["state"] = "in"  # (a replay part-way through: the game is "on", not yet "Final")
            out["detail"] = ""
        out["step"] = n
        di, play = plays[n]
        is_home = lambda tid: str(tid) == home["id"]
        u = lambda point: self._u(point, is_home)
        away["score"], home["score"] = _int(play.get("awayScore")), _int(play.get("homeScore"))
        end = play.get("end") or {}
        offense = (end.get("team") or {}).get("id") or ((play.get("start") or {}).get("team") or {}).get("id")
        out["possession"] = "home" if is_home(offense) else "away" if offense else None
        out["ball"] = u(end)
        down, dist = _int(end.get("down")), _int(end.get("distance"))
        out["down"], out["distance"] = down, dist
        out["down_text"] = end.get("shortDownDistanceText") or ""
        out["spot_text"] = end.get("possessionText") or ""
        fd = None
        if out["ball"] is not None and down and dist and out["possession"]:
            fd = out["ball"] + (dist if out["possession"] == "away" else -dist)
            fd = max(0.0, min(100.0, fd))
        out["first_down"] = fd
        out["period"] = ((play.get("period") or {}).get("number"))
        out["clock"] = ((play.get("clock") or {}).get("displayValue")) or ""
        out["last"] = self._play(play, is_home)
        drive = drives[di]
        so_far = [self._play(p, is_home) for j, p in plays if j == di][: sum(1 for j, _ in plays[: n + 1] if j == di)]
        team_id = str((drive.get("team") or {}).get("id") or "")
        done = n == len(plays) - 1 or plays[n + 1][0] != di
        moving = [p for p in so_far if p["kind"] not in ("timeout", "break", "penalty", "kickoff")]
        out["drive"] = {"side": "home" if is_home(team_id) else "away", "plays": so_far,
                        "description": drive.get("description") if done and drive.get("description") else
                        "%d plays, %s yds" % (len(moving), _yards(moving)),
                        "result": drive.get("displayResult") if done else ""}
        win = {str(w.get("playId")): w.get("homeWinPercentage") for w in summary.get("winprobability") or []}
        out["win_home"] = next((win[str(p.get("id"))] for _, p in reversed(plays[: n + 1]) if str(p.get("id")) in win),
                               None)
        out["scoring"] = [self._score(p, teams) for _, p in plays[: n + 1] if p.get("scoringPlay")][-12:]
        return out

    @staticmethod
    def _u(point: Dict[str, Any], is_home: Callable[[Any], bool]) -> Optional[float]:
        """A play's start/end -> yards from the away team's goal line (0 = the left goal line, 100 = the right)."""
        ytez = _num(point.get("yardsToEndzone"))
        team = (point.get("team") or {}).get("id")
        if ytez is None or team is None:
            return None
        return ytez if is_home(team) else 100.0 - ytez

    def _play(self, p: Dict[str, Any], is_home: Callable[[Any], bool]) -> Dict[str, Any]:
        start, end = p.get("start") or {}, p.get("end") or {}
        offense = (start.get("team") or {}).get("id")
        text = re.sub(r"^\(\s*(?:shotgun|no huddle(?:,\s*shotgun)?)\s*\)\s*", "", str(p.get("text") or "").strip(),
                      flags=re.IGNORECASE)
        return {"id": str(p.get("id") or ""), "kind": play_kind(p), "text": text,
                "yards": _int(p.get("statYardage")), "from": self._u(start, is_home), "to": self._u(end, is_home),
                "side": _side(text), "team": "home" if is_home(offense) else "away" if offense else None,
                "turnover": bool(p.get("isTurnover")), "scoring": bool(p.get("scoringPlay")),
                "period": (p.get("period") or {}).get("number"),
                "clock": (p.get("clock") or {}).get("displayValue") or ""}

    @staticmethod
    def _score(p: Dict[str, Any], teams: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        return {"text": re.sub(r"^\(.*?\)\s*", "", str(p.get("text") or "")).split(" (")[0][:120],
                "kind": play_kind(p), "period": (p.get("period") or {}).get("number"),
                "clock": (p.get("clock") or {}).get("displayValue") or "",
                "away": _int(p.get("awayScore")), "home": _int(p.get("homeScore"))}

    @staticmethod
    def _live_overrides(out: Dict[str, Any], comp: Dict[str, Any]) -> None:
        """While a game is on, the scoreboard's clock and timeouts are newer than the last play's."""
        status = comp.get("status") or {}
        if status.get("displayClock"):
            out["clock"] = status["displayClock"]
        if status.get("period"):
            out["period"] = status["period"]
        out["detail"] = ((status.get("type") or {}).get("shortDetail")) or out.get("detail", "")
        sit = comp.get("situation") or {}
        for side in ("home", "away"):
            t = _int(sit.get(side + "Timeouts"))
            if t is not None:
                out[side]["timeouts"] = t
        if sit.get("shortDownDistanceText"):
            out["down_text"] = sit["shortDownDistanceText"]
        if sit.get("possessionText"):
            out["spot_text"] = sit["possessionText"]
        out["red_zone"] = bool(sit.get("isRedZone"))


    def helmet(self, abbr: str, left: bool) -> Optional[str]:
        """The file of a team's helmet picture, or None (the page then draws one)."""
        abbr = str(abbr or "").upper()
        if abbr not in NICKNAMES or not self.helmet_dir:
            return None
        # (absolute: Flask's send_file reads a relative path from the web package's folder, not Sentinel's)
        path = os.path.abspath(os.path.join(self.helmet_dir, abbr.lower() + ("_left" if left else "") + ".png"))
        return path if os.path.isfile(path) else None


def _int(value: Any) -> Optional[int]:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _yards(plays: List[Dict[str, Any]]) -> int:
    return sum(p["yards"] or 0 for p in plays)


def _when(iso: Any) -> Optional[float]:
    """ESPN's '2026-12-20T18:00Z' -> epoch seconds."""
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None

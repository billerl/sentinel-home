"""
Live football scores for the camera screens: a slim bar above the music bar while a followed team plays.

From ESPN's public NFL scoreboard (free, no account or key; nothing about the house is sent). The server fetches
it, shared by every screen, and only while someone is looking: every 30 seconds while a followed team's game is on
(or about to start), else every 10 minutes. Teams are ESPN's abbreviations in the ``sports_teams`` setting
("CLE, GB"); empty = off, and nothing is fetched.
"""

import calendar
import json
import re
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from sentinel.logging_utils import app_logger

SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
LIVE_REFRESH_S = 30
IDLE_REFRESH_S = 10 * 60
RETRY_S = 2 * 60
SOON_S = 30 * 60  # a game starting this soon: refresh as if it were on, and show it ("1:00 PM")
FINAL_SHOW_S = 30 * 60  # a finished game stays on the bar this long after we saw it end
MAX_TEAMS = 8


def parse_teams(value: Any) -> List[str]:
    """"cle, GB" -> ["CLE", "GB"]: ESPN team abbreviations (2-4 letters)."""
    words = re.split(r"[\s,;/]+", str(value if isinstance(value, str) else "").upper())
    teams = []
    for w in words:
        if w and w not in teams:
            if not re.fullmatch(r"[A-Z]{2,4}", w):
                raise ValueError("enter team abbreviations like CLE, GB")
            teams.append(w)
    if len(teams) > MAX_TEAMS:
        raise ValueError(f"at most {MAX_TEAMS} teams")
    return teams


def _side(c: Dict[str, Any]) -> Dict[str, Any]:
    team = c.get("team") or {}
    color = str(team.get("color") or "")
    return {"abbr": team.get("abbreviation", ""), "name": team.get("shortDisplayName") or team.get("name", ""),
            "score": str(c.get("score") or "0"), "color": color if re.fullmatch(r"[0-9a-fA-F]{6}", color) else ""}


class Scores:
    def __init__(self, settings: Dict[str, Any], fetch: Optional[Callable[[], bytes]] = None) -> None:
        self.settings = settings
        self._fetch = fetch or self._http
        self._lock = threading.Lock()
        self._games: List[Dict[str, Any]] = []  # every game of the week on ESPN's board, as _game() makes them
        self._fetched = 0.0
        self._failed = 0.0
        self._busy = False
        self._ended: Dict[str, float] = {}  # game id -> when we first saw it final

    def teams(self) -> List[str]:
        try:
            return parse_teams(self.settings.get("sports_teams", ""))
        except ValueError:
            return []

    @staticmethod
    def _http() -> bytes:
        req = urllib.request.Request(SCOREBOARD_URL, headers={"User-Agent": "sentinel-home"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read()

    def current(self, now: Optional[float] = None) -> Dict[str, Any]:
        """The followed teams' games worth showing now (on, about to start, or just finished). Starts a refresh in
        the background when the last one is old; the caller gets what is known now."""
        now = time.time() if now is None else now
        teams = self.teams()
        if not teams:
            return {"configured": False, "games": []}
        with self._lock:
            shown = [g for g in self._games if {g["away"]["abbr"], g["home"]["abbr"]} & set(teams)
                     and self._worth_showing(g, now)]
            wait = LIVE_REFRESH_S if any(self._busy_soon(g, now) for g in self._games
                                         if {g["away"]["abbr"], g["home"]["abbr"]} & set(teams)) else IDLE_REFRESH_S
            due = now - self._fetched >= wait and now - self._failed >= min(wait, RETRY_S) and not self._busy
            if due:
                self._busy = True
        if due:
            threading.Thread(target=self.refresh, name="scores", daemon=True).start()
        return {"configured": True, "games": shown}

    def _worth_showing(self, g: Dict[str, Any], now: float) -> bool:
        if g["state"] == "in":
            return True
        if g["state"] == "pre":
            return 0 <= g["start"] - now <= SOON_S
        return now - self._ended.get(g["id"], now) <= FINAL_SHOW_S and g["id"] in self._ended

    @staticmethod
    def _busy_soon(g: Dict[str, Any], now: float) -> bool:
        return g["state"] == "in" or (g["state"] == "pre" and g["start"] - now <= SOON_S)

    def refresh(self) -> None:
        try:
            data = json.loads(self._fetch())
            games = [self._game(e) for e in data.get("events", [])]
            games = [g for g in games if g is not None]
            now = time.time()
            with self._lock:
                for g in games:
                    if g["state"] == "post":
                        self._ended.setdefault(g["id"], now)
                live_ids = {g["id"] for g in games}
                self._ended = {k: v for k, v in self._ended.items() if k in live_ids}
                self._games, self._fetched = games, now
        except Exception as e:
            with self._lock:
                self._failed = time.time()
            app_logger.log("warning", "scores_fetch_failed", error_message=str(e)[:200], component="sports",
                           action="refresh")
        finally:
            with self._lock:
                self._busy = False

    @staticmethod
    def _game(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            comp = event["competitions"][0]
            sides = {c.get("homeAway"): c for c in comp["competitors"]}
            status = comp.get("status") or event.get("status") or {}
            kind = status.get("type") or {}
            situation = comp.get("situation") or {}
            start = calendar.timegm(time.strptime(event["date"][:16], "%Y-%m-%dT%H:%M"))  # ESPN gives UTC ("...18:00Z")
            return {"id": str(event["id"]), "state": kind.get("state", "pre"), "detail": kind.get("shortDetail", ""),
                    "start": start, "away": _side(sides["away"]), "home": _side(sides["home"]),
                    "possession": next((s["team"]["abbreviation"] for s in comp["competitors"]
                                        if s.get("id") and s.get("id") == situation.get("possession")), None),
                    "redzone": bool(situation.get("isRedZone"))}
        except (KeyError, IndexError, TypeError, ValueError):
            return None

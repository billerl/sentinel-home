"""
A second and third opinion on whose car is parked: two small vision AIs (the offline helper's Ollama on this PC)
look at the same photo the fingerprints did, and the three vote.

- The fingerprints' best guess is one vote (``HouseholdStore.scores``).
- The first AI (Qwen 3.5 4B by default) is told what each family car looks like (``Vehicle.looks``, written by
  the family: "red Toyota Tacoma pickup with a ladder rack") and picks one, or none of them.
- Only when those two disagree is the second AI (Gemma 3 4B) asked: when they agree, its vote can't change the
  result, and it takes this PC about a minute per photo.
- Two of three agreeing wins; all three different = not sure.

Measured 2026-12-01 on 51 of the family's labelled photos (each against photos from other days): fingerprints
alone 39 right; this vote 44 right, 2 wrong, 5 not sure. Night photos are the weak spot (no paint colour).

It writes down what it thinks (``car_votes.jsonl`` + the photo, and a ``car_vote`` log line), so it can be compared
with the names the tracker gives. Each parked car is voted on once per light (day / infrared). It runs one photo at
a time at low priority, and skips quietly when Ollama or the models aren't there.

Since 2026-12-04 (the family asked) it may also name a car: before asking "whose car is this?" about a car parked
in daylight, the tracker waits for its vote, and a family car that two of the three name is taken without asking
(``names``, setting ``car_vote_names``). Compared with the tracker's names it was right 12 times and wrong once by
day, but wrong 4 times in 9 in infrared, so night photos never name a car.
"""

import base64
import collections
import json
import os
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from sentinel.logging_utils import app_logger

AI_URL = "http://127.0.0.1:11434"
MODELS = ("qwen3.5:4b", "gemma3:4b")  # first opinion, tie-breaker
THREADS = 3
KEEP_ALIVE = "30s"  # let the AI leave memory between cars: it grew to the service's 10 GB cap over ~25 photos in a row
TIMEOUT_S = 300
QUEUE_MAX = 12
KEEP_DAYS = 14  # photos and lines kept for checking
READY_CACHE_S = 600
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXY"
TYPES = ["sedan", "suv", "pickup", "minivan", "van", "hatchback", "coupe", "tractor", "other"]


def prompt(cars: List[Tuple[str, str]], night: bool) -> str:
    """The question for one photo. ``cars``: (letter, what it looks like); the last letter is "none of these"."""
    light = (" It was taken at night in infrared, so it is black and white and the paint colour can't be seen: say colour "
             "\"unknown\" and go by shape.") if night else ""
    listing = "\n".join(f"{letter}: {looks}" for letter, looks in cars)
    return ("This is a security-camera photo, taken from above, of a vehicle in a family's driveway." + light +
            " Judge only the vehicle in the middle of the photo: ignore any other vehicle cut off at the edges."
            " About that vehicle, answer in JSON:\n"
            "type: " + ", ".join(TYPES[:-1]) + " or other\n"
            "colour: its main paint colour\n"
            "make: its brand (for example Ford, Honda, Jeep, GMC, Mercedes-Benz), or \"unknown\"\n"
            "family_car: the letter of the family car it most likely is, or " + cars[-1][0] + " if none fits:\n" + listing)


def schema(letters: List[str]) -> Dict[str, Any]:
    return {"type": "object", "properties": {
        "type": {"type": "string", "enum": TYPES}, "colour": {"type": "string"}, "make": {"type": "string"},
        "family_car": {"type": "string", "enum": letters}}, "required": ["type", "colour", "make", "family_car"]}


NONE = 0  # a vote for "none of the family's cars"


def tally(votes: List[Optional[int]]) -> Optional[int]:
    """The car (or NONE) that at least two of the votes name; None when they all differ. A missing vote is None."""
    counts = collections.Counter(v for v in votes if v is not None)
    if not counts:
        return None
    best, n = counts.most_common(1)[0]
    return best if n >= 2 else None


class CarVote:
    def __init__(self, settings: Dict, store, folder: str, fetch: Optional[Callable[..., bytes]] = None) -> None:
        self.settings = settings
        self.store = store  # HouseholdStore: the family's cars and what they look like
        self.folder = folder  # recorded_videos: car_votes.jsonl and .car_votes/ photos
        self.photos = os.path.join(folder, ".car_votes")
        self.log_path = os.path.join(folder, "car_votes.jsonl")
        self._fetch = fetch or self._http
        self._queue: "collections.deque[Dict]" = collections.deque()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._ready: Tuple[float, bool] = (0.0, False)
        self._thread: Optional[threading.Thread] = None
        self.busy: Optional[Callable[[], bool]] = None  # the offline helper is answering someone: wait for it

    # ------------------------------------------------------------ settings
    def enabled(self) -> bool:
        return bool(self.settings.get("car_vote_enabled", True))

    def names(self) -> bool:
        """May its vote name an unknown parked car (instead of asking the family)?"""
        return self.enabled() and bool(self.settings.get("car_vote_names", True))

    def models(self) -> Tuple[str, str]:
        chosen = list(self.settings.get("car_vote_models") or MODELS)
        return (chosen + list(MODELS))[0], (chosen + list(MODELS))[1]

    def _ai(self) -> str:
        return str(self.settings.get("offline_ai_url") or AI_URL).rstrip("/")

    @staticmethod
    def _http(url: str, body: Optional[bytes] = None, timeout: float = 10) -> bytes:
        req = urllib.request.Request(url, body, {"Content-Type": "application/json"} if body else {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()

    def ready(self) -> bool:
        """Ollama is up and has both models (checked at most every 10 minutes)."""
        at, ok = self._ready
        if time.time() - at < READY_CACHE_S:
            return ok
        try:
            names = {m.get("name") for m in json.loads(self._fetch(self._ai() + "/api/tags")).get("models", [])}
            ok = all(m in names for m in self.models())
        except Exception:
            ok = False
        self._ready = (time.time(), ok)
        return ok

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._thread is None:
            os.makedirs(self.photos, exist_ok=True)
            self._thread = threading.Thread(target=self._run, name="car-vote", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def submit(self, job: Dict[str, Any]) -> bool:
        """Queue a photo for a vote (from the tracker, outside its lock). ``job``: camera, parking, night, jpeg (the
        224 px crop), tracker (its current name for the car or None), fingerprint {vehicle id: score}, and optionally
        on_result(vehicle id, NONE or None) for a car waiting to be named (it goes to the front of the queue)."""
        if not self.enabled() or not job.get("jpeg"):
            return False
        with self._lock:
            if len(self._queue) >= QUEUE_MAX:
                return False  # a pile-up (many cars at once): the newest wait for the next light change
            if job.get("on_result"):
                self._queue.appendleft(job)  # someone may be asked about it: it goes first
            else:
                self._queue.append(job)
        self._wake.set()
        return True

    def _run(self) -> None:
        last_prune = 0.0
        while not self._stop.is_set():
            self._wake.wait(60)
            self._wake.clear()
            while not self._stop.is_set():
                with self._lock:
                    job = self._queue.popleft() if self._queue else None
                if job is None:
                    break
                while self.busy is not None and self.busy() and not self._stop.is_set():
                    self._stop.wait(5)
                outcome = None
                try:
                    if self.ready():
                        result = self.vote(job)
                        outcome = result["result"]
                        self.record(job, result)
                except Exception as e:  # (one bad photo mustn't stop the rest)
                    app_logger.log("warning", "car_vote_failed", error_message=str(e)[:200], component="car_vote",
                                   action="vote")
                self.answer(job, outcome)
            if time.time() - last_prune > 6 * 3600:
                last_prune = time.time()
                self.prune()

    # ---------------------------------------------------------------- vote
    def cars(self) -> List[Tuple[str, str, int]]:
        """(letter, what it looks like, vehicle id) for each family car with a description, then "none of these"."""
        known = [(v.looks.strip(), v.id) for v in self.store.vehicles() if getattr(v, "looks", "").strip()]
        out = [(LETTERS[i], looks, vid) for i, (looks, vid) in enumerate(known[:len(LETTERS) - 1])]
        return out + [(LETTERS[len(out)], "none of these", NONE)]

    def ask(self, model: str, jpeg: bytes, night: bool, cars: List[Tuple[str, str, int]]) -> Dict[str, Any]:
        """One AI's answer: vehicle id (NONE = none of these) plus what it saw, and how long it took."""
        letters = [c[0] for c in cars]
        body = json.dumps({"model": model, "stream": False, "think": False, "keep_alive": KEEP_ALIVE,
                           "format": schema(letters),
                           "options": {"temperature": 0, "num_thread": int(self.settings.get("offline_ai_threads") or THREADS),
                                       "num_predict": 200},
                           "messages": [{"role": "user", "content": prompt([(c[0], c[1]) for c in cars], night),
                                         "images": [base64.b64encode(jpeg).decode()]}]}).encode()
        started = time.time()
        reply = json.loads(self._fetch(self._ai() + "/api/chat", body, timeout=TIMEOUT_S))
        answer = json.loads((reply.get("message") or {}).get("content") or "{}")
        pick = dict((c[0], c[2]) for c in cars).get(answer.get("family_car"))
        return {"model": model, "pick": pick, "type": answer.get("type"), "colour": answer.get("colour"),
                "make": answer.get("make"), "seconds": round(time.time() - started, 1)}

    def vote(self, job: Dict[str, Any]) -> Dict[str, Any]:
        cars = self.cars()
        scores = job.get("fingerprint") or {}
        print_vote = max(scores, key=scores.get) if scores else None
        first_model, second_model = self.models()
        first = self.ask(first_model, job["jpeg"], bool(job.get("night")), cars)
        second = None
        if first["pick"] is None or first["pick"] != print_vote:
            second = self.ask(second_model, job["jpeg"], bool(job.get("night")), cars)
        votes = [print_vote, first["pick"], second["pick"] if second else first["pick"]]
        return {"fingerprint": print_vote, "first": first, "second": second, "result": tally(votes),
                "cars": {c[0]: c[2] for c in cars}}

    @staticmethod
    def answer(job: Dict[str, Any], outcome: Optional[int]) -> None:
        """Tell whoever waits for this vote (the tracker, about to ask the family) what it came to."""
        callback = job.get("on_result")
        if callback is not None:
            try:
                callback(outcome)
            except Exception as e:
                app_logger.log("warning", "car_vote_failed", error_message=str(e)[:200], component="car_vote",
                               action="answer")

    # -------------------------------------------------------------- record
    def record(self, job: Dict[str, Any], result: Dict[str, Any]) -> None:
        ts = float(job.get("ts") or time.time())
        name = f"{int(ts * 1000)}.jpg"
        try:
            os.makedirs(self.photos, exist_ok=True)
            with open(os.path.join(self.photos, name), "wb") as handle:
                handle.write(job["jpeg"])
        except OSError:
            name = ""
        scores = job.get("fingerprint") or {}
        line = {"ts": ts, "camera": job.get("camera", ""), "parking": job.get("parking", ""), "night": bool(job.get("night")),
                "photo": name, "tracker": job.get("tracker"),
                "fingerprint_scores": {str(k): round(v, 3) for k, v in sorted(scores.items(), key=lambda kv: -kv[1])[:3]},
                **{k: v for k, v in result.items() if k != "cars"}}
        with open(self.log_path, "a") as handle:
            handle.write(json.dumps(line) + "\n")
        first, second = result["first"], result["second"]
        app_logger.log("info", "car_vote", camera_display=job.get("camera", ""), night=bool(job.get("night")),
                       tracker=job.get("tracker"), fingerprint=result["fingerprint"], first=first["pick"],
                       second=second["pick"] if second else None, result=result["result"],
                       seconds=round(first["seconds"] + (second["seconds"] if second else 0), 1),
                       component="car_vote", action="vote")

    def prune(self) -> None:
        cutoff = time.time() - KEEP_DAYS * 86400
        try:
            for name in os.listdir(self.photos):
                path = os.path.join(self.photos, name)
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            if os.path.exists(self.log_path):
                with open(self.log_path) as handle:
                    keep = [line for line in handle if json.loads(line).get("ts", 0) >= cutoff]
                tmp = self.log_path + ".tmp"
                with open(tmp, "w") as handle:
                    handle.writelines(keep)
                os.replace(tmp, self.log_path)
        except (OSError, ValueError):
            pass

    def recent(self, limit: int = 200) -> List[Dict[str, Any]]:
        """The newest votes, newest first (for checking them against the tracker's names)."""
        try:
            with open(self.log_path) as handle:
                lines = handle.readlines()[-limit:]
        except OSError:
            return []
        return [json.loads(line) for line in reversed(lines) if line.strip()]

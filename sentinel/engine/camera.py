"""
One camera's pipeline: capture -> motion analysis -> recording, in its own thread.

The pipeline owns reconnecting its camera, so one camera dropping never affects
the others. It reports what happens (motion, finished clips, up/down) to the
engine through callbacks; it never touches Telegram, audio or the web directly.
"""

import os
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import cv2
import numpy as np

from sentinel.constants import MIN_CONTOUR_AREA, MOTION_COOLDOWN, VAR_THRESHOLD
from sentinel.detection import MotionDetector
from sentinel.logging_utils import app_logger, redact
from sentinel.recordings.hd_recorder import HDRecorder, main_stream_url

if TYPE_CHECKING:
    from sentinel.engine.objects import DetectionWorker, ObjectEvent
    from sentinel.recordings import RecordingStore
    from sentinel.web.frame_broker import FrameBroker

CLIP_REQUEST_REASON = "telegram_clip_request"
RECONNECT_BACKOFF_MAX = 120.0


def camera_host(source: object, display_name: str = "") -> str:
    """Stable, credential-free key for a camera (its IP/hostname)."""
    if isinstance(source, str):
        host = urlparse(source).hostname
        if host:
            return host
    return display_name or str(source)


def zoomed_view(frame: np.ndarray, box: Tuple[int, int, int, int], width: int = 960) -> Tuple[np.ndarray, Tuple[int, int, int, int]]:
    """A 16:9 close-up around ``box`` (about 4x its size), scaled to ``width``; returns (image, box in it)."""
    fh, fw = frame.shape[:2]
    x, y, w, h = box
    cw = int(min(fw, max(4 * w, 4 * h * 16 / 9, 480)))
    ch = int(min(fh, cw * 9 / 16))
    x0 = int(min(max(0, x + w / 2 - cw / 2), fw - cw))
    y0 = int(min(max(0, y + h / 2 - ch / 2), fh - ch))
    scale = width / cw
    crop = cv2.resize(frame[y0:y0 + ch, x0:x0 + cw], (width, int(ch * scale)), interpolation=cv2.INTER_AREA)
    return crop, (int((x - x0) * scale), int((y - y0) * scale), int(w * scale), int(h * scale))


def draw_zones_and_lines(frame: np.ndarray, profile: Dict[str, Any]) -> np.ndarray:
    """Draw a profile's zones (cyan) and entry lines (magenta) onto ``frame`` in place."""
    height, width = frame.shape[:2]
    for zone in profile.get("active_zones", []):
        points = np.array(
            [[int(p[0] * width), int(p[1] * height)] for p in zone if len(p) == 2],
            dtype=np.int32,
        )
        if len(points) >= 3:
            cv2.polylines(frame, [points], True, (255, 255, 0), 2)
    for line in profile.get("entry_lines", []):
        if len(line) != 2:
            continue
        p1 = (int(line[0][0] * width), int(line[0][1] * height))
        p2 = (int(line[1][0] * width), int(line[1][1] * height))
        cv2.line(frame, p1, p2, (255, 0, 255), 2)
    return frame


class CameraPipeline:
    """Runs one camera in a background thread."""

    def __init__(
        self,
        camera_id: str,
        source: object,
        display_name: str,
        profile: Dict[str, Any],
        *,
        recording_store: Optional["RecordingStore"],
        frame_broker: Optional["FrameBroker"],
        settings: Callable[[], Dict[str, Any]],
        on_motion: Callable[["CameraPipeline"], None],
        on_clip: Callable[["CameraPipeline", str, str, List[str]], None],
        on_status: Callable[["CameraPipeline", bool, Optional[str]], None],
        detection_worker: Optional["DetectionWorker"] = None,
        on_object: Optional[Callable[["CameraPipeline", "ObjectEvent"], None]] = None,
        on_maybe_person: Optional[Callable[["CameraPipeline", Any], None]] = None,
    ) -> None:
        self.camera_id = camera_id
        self.source = source
        self.display_name = display_name
        self.host = camera_host(source, display_name)
        self.profile = profile
        self.detector = MotionDetector()
        self.detector.set_recording_identity(recording_store, self.host, display_name)
        self._store = recording_store
        self.hd: Optional[HDRecorder] = None
        self._last_hd_grab = 0.0
        self._broker = frame_broker
        self._settings = settings
        self._on_motion = on_motion
        self._on_clip = on_clip
        self._on_status = on_status
        self._detections = detection_worker
        self._on_object = on_object
        self._on_maybe_person = on_maybe_person  # routines: a moving person too unsure for an alert
        self._clip_labels: set = set()
        self._clip_checked = False  # object detection looked at this clip (so "no labels" means nothing was there)
        self._backoff = 0.0  # reconnect wait, kept across _run_once rounds
        self._frame_error_at = -1e9
        self.tracker = None
        if detection_worker is not None:
            from sentinel.engine.objects import CameraObjectTracker

            memory = None
            if recording_store is not None:
                memory = os.path.join(recording_store.root, ".object_memory.json")
            self.tracker = CameraObjectTracker(self.host, memory)
            self.tracker.person_min_score = float(profile.get("person_min_score", self.tracker.person_min_score))

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._pending_clip_chats: List[str] = []
        self._clip_chats: List[str] = []
        self.last_clip_labels: List[str] = []
        self._last_publish = 0.0
        self.connected = False
        self._status_known = False
        self.last_frame_time = 0.0
        self.apply_profile(profile)

    # ------------------------------------------------------------ configuration
    def apply_profile(self, profile: Dict[str, Any]) -> None:
        """Push a camera profile's settings into the detector."""
        self.profile = profile
        d = self.detector
        d.set_cam_orientation(str(self._settings().get("cam_orientation", "horizontal")))
        d.set_min_contour_area(int(profile.get("min_contour_area", MIN_CONTOUR_AREA)))
        new_var = int(profile.get("var_threshold", VAR_THRESHOLD))
        if new_var != d.var_threshold:
            d.update_var_threshold(new_var)
        d.set_recording_enabled(bool(profile.get("recording_enabled", True)))
        d.set_motion_cooldown(float(profile.get("motion_cooldown", MOTION_COOLDOWN)))
        d.set_active_zones(profile.get("active_zones", []))
        d.set_entry_lines(profile.get("entry_lines", []))
        d.set_entry_direction(profile.get("entry_direction", "outside_to_inside"))
        if getattr(self, "tracker", None) is not None and "person_min_score" in profile:
            self.tracker.person_min_score = float(profile["person_min_score"])
        d.set_night_bug_filter(
            bool(profile.get("night_bug_filter_enabled", True)),
            int(profile.get("night_bug_start_hour", 20)),
            int(profile.get("night_bug_end_hour", 6)),
        )

    def request_clip(self, chat_ids: List[str]) -> None:
        """Record a clip as soon as possible and deliver it to ``chat_ids``."""
        with self._lock:
            self._pending_clip_chats.extend(c for c in chat_ids if c not in self._pending_clip_chats)

    def snapshot(self) -> Optional[np.ndarray]:
        """Latest clean (un-annotated) frame."""
        return self.detector.get_last_raw_frame()

    # --------------------------------------------------------------- lifecycle
    def hd_source(self) -> Optional[str]:
        """Main-stream URL for high-res recording, or None when disabled/unknown."""
        if not self.profile.get("hd_recording", True) or not isinstance(self.source, str):
            return None
        return self.profile.get("record_source") or main_stream_url(self.source)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        url = self.hd_source()
        if url and self._store is not None:
            self.hd = HDRecorder(url, self.host)
            self.hd.start()
        self._thread = threading.Thread(
            target=self._run, name=f"camera-{self.host}", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the thread and finalize any clip in progress."""
        self._stop.set()
        self.detector.stop_camera()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)
        self._deliver_completed_clip()  # clip finalized by stop_camera
        if self.hd is not None:
            self.hd.stop()
            self.hd = None
        if self._broker is not None:
            self._broker.unpublish(self.camera_id)

    # ------------------------------------------------------------------- loop
    def _feed_fps(self) -> int:
        try:
            return max(5, min(30, int(self._settings().get("feed_fps", 15))))
        except (TypeError, ValueError):
            return 15

    def _run(self) -> None:
        # One error used to end this thread for good while the camera still showed as online with a frozen picture
        # (bug hunt 2026-11-13): now it's logged, the camera is shown as down, and it reconnects
        while not self._stop.is_set():
            try:
                if self._run_once():
                    return
            except Exception as e:
                app_logger.log("error", "camera_thread_error", camera_ip=self.host, camera_display=self.display_name,
                               error_message=redact(str(e))[:200], component="camera_pipeline", action="run")
                try:
                    self._set_connected(False, f"error: {e}")
                    if self._broker is not None:
                        self._broker.unpublish(self.camera_id)
                    self.detector.stop_camera()
                except Exception:
                    pass
                self._stop.wait(5)

    def _run_once(self) -> bool:
        """One connect-and-watch round; True when the thread should end (stopped, or reconnecting is off)."""
        backoff = self._backoff
        while not self._stop.is_set():
            if not self._connect():
                settings = self._settings()
                if not settings.get("auto_reconnect_enabled", True):
                    return True
                base = float(settings.get("reconnect_interval_seconds", 15))
                backoff = self._backoff = min(RECONNECT_BACKOFF_MAX, max(base, backoff * 2 or base))
                self._stop.wait(backoff)
                continue
            backoff = self._backoff = 0.0
            self._process_frames()
            if self._stop.is_set():
                break
            self._set_connected(False, self.detector.last_error_message or "stream dropped")
            if self._broker is not None:
                self._broker.unpublish(self.camera_id)
            if not self._settings().get("auto_reconnect_enabled", True):
                return True
            self._stop.wait(float(self._settings().get("reconnect_interval_seconds", 15)))
        return True

    def _connect(self) -> bool:
        ok = self.detector.start_camera(self.source, target_fps=self._feed_fps())
        if ok:
            self._set_connected(True, None)
        else:
            self._set_connected(False, self.detector.last_error_message or "connect failed")
        return ok

    def _frame_error(self, e: Exception) -> None:
        """Logged at most once a minute per camera (a failure that repeats every frame would flood the log)."""
        now = time.monotonic()
        if now - self._frame_error_at >= 60:
            self._frame_error_at = now
            app_logger.log("error", "camera_frame_error", camera_ip=self.host, camera_display=self.display_name,
                           error_message=redact(str(e))[:200], component="camera_pipeline", action="frame")

    def _set_connected(self, connected: bool, error: Optional[str]) -> None:
        if self._status_known and connected == self.connected:
            return
        self._status_known = True
        self.connected = connected
        app_logger.log(
            "info" if connected else "error",
            "camera_connected" if connected else "camera_down",
            camera_ip=self.host,
            camera_display=self.display_name,
            error_message=redact(error) if error else None,
            component="camera_pipeline",
            action="connect",
        )
        try:
            self._on_status(self, connected, error)
        except Exception as e:  # (an alert handler failing mustn't take the camera down)
            self._frame_error(e)

    def _process_frames(self) -> None:
        interval = 1.0 / self._feed_fps()
        while not self._stop.is_set():
            loop_start = time.time()
            annotated, raw, _rects, motion, _rec_status = self.detector.detect_motion()
            if not self.detector.feed_active:
                return
            if annotated is None:
                continue  # transient read error; detector counts failures
            self.last_frame_time = loop_start

            try:
                self._start_requested_clip(raw)
                self._publish(annotated, raw)
                if self._detections is not None and raw is not None and self.detector.activity_streak > 0:
                    self._detections.submit(self.host, raw, self._handle_detections)
                if motion:
                    self._on_motion(self)
                self._deliver_completed_clip()
            except Exception as e:  # (one frame's alert, routine or clip labels failing mustn't stop the camera)
                self._frame_error(e)

            wait = interval - (time.time() - loop_start)
            if wait > 0:
                self._stop.wait(wait)

    def _deliver_completed_clip(self) -> None:
        """Report a finished clip, upgraded to the high-res version with pre-roll when available."""
        path, reason = self.detector.consume_last_completed_recording()
        if not path:
            return
        chats: List[str] = []
        if reason == CLIP_REQUEST_REASON:
            chats, self._clip_chats = self._clip_chats, []
        span = self.detector.last_completed_span
        if span and span[2] is not None and self._store is not None:
            if self._clip_labels:
                self._store.set_labels(span[2], sorted(self._clip_labels))
            elif self._clip_checked:
                self._store.mark_checked(span[2])  # grey, and known to be: the motion-only cleanup may take it
        labels, self._clip_labels, self._clip_checked = sorted(self._clip_labels), set(), False
        self.last_clip_labels = labels
        hd = self.hd
        if hd is not None and hd.running and span and span[2] is not None:
            start_ts, end_ts, record_id = span
            hd_out = os.path.splitext(path)[0] + "_hd.mp4"

            def _done(hd_path: Optional[str]) -> None:
                if hd_path and self._store is not None:
                    self._store.attach_hd(record_id, hd_path)
                self._on_clip(self, hd_path or path, reason, chats)

            if hd.request_clip(start_ts, end_ts, hd_out, _done):
                return
        self._on_clip(self, path, reason, chats)

    # ------------------------------------------------------------ objects
    def zone_name_at(self, point: Tuple[int, int], width: int, height: int) -> Optional[str]:
        names = self.profile.get("zone_names") or []
        for i, zone in enumerate(self.profile.get("active_zones") or []):
            if i >= len(names) or not names[i]:
                continue
            poly = np.array([[int(px * width), int(py * height)] for px, py in zone], dtype=np.int32)
            if len(poly) >= 3 and cv2.pointPolygonTest(poly, (float(point[0]), float(point[1])), False) >= 0:
                return names[i]
        return None

    def _handle_detections(self, detections, frame: np.ndarray, ts: float) -> None:
        """Runs on the detection worker thread."""
        from sentinel.engine.objects import wants_type_check

        self._clip_checked = True

        h, w = frame.shape[:2]

        def in_zone(box) -> bool:
            with self.detector._lock:
                return self.detector._box_in_active_zone(*box, w, h)

        ready = self.tracker.update(detections, frame, ts, in_zone)
        packages = getattr(self._detections, "packages", None)
        if packages is not None and any(d.group == "person" and d.score >= 0.45 for d in detections):
            packages.visit(self.display_name, ts)  # someone at the door: anything new after they leave may be a parcel
        confirmed = [t for t in self.tracker.tracks if t.hits >= 2 and t.best_score >= 0.5]
        self._light_for_cars(confirmed, frame, in_zone)
        checker = getattr(self._detections, "subject_checker", None)
        for track in confirmed + [t for t in ready if t not in confirmed]:
            if track.group in ("person", "animal") and not track.subject_checked:
                self._check_subject(checker, track)
        confirmed = [t for t in confirmed if not t.not_a_subject]
        if self._on_maybe_person is not None:
            for track in self.tracker.maybe_people(in_zone, w):
                self._on_maybe_person(self, track)
        if self.detector.recording:
            # A parked car seen while the wind moves the trees doesn't make it a "car" clip.
            self._clip_labels.update(
                t.label for t in confirmed
                if t.group != "vehicle" or t.vehicle_moved(w))
        classifier = getattr(self._detections, "vehicle_classifier", None)
        presence = getattr(self._detections, "presence", None)
        if presence is not None:
            self._watch_spots(presence, detections, frame, ts)
        for track in ready:
            if track.not_a_subject:
                continue  # a bin or a fan, not a person
            if track.group == "vehicle" and presence is not None and self._parked_car_stays(presence, track, detections, frame):
                continue
            if classifier is not None and wants_type_check(track):
                if self._check_in_hd_later(classifier, track, confirmed, ts, first=True):
                    continue  # reported once the HD look is done
                self._check_vehicle_type(classifier, track)
            self._report_track(track, confirmed, ts)
        if classifier is None:
            return
        # Vehicles that already alerted get another look as they come closer: a van that
        # pulls up to the curb is much easier to recognise than when it first appeared.
        for track in self.tracker.tracks:
            if track.alerted and track.type_checks and wants_type_check(track):
                if self._check_in_hd_later(classifier, track, confirmed, ts, first=False):
                    continue
                if self._check_vehicle_type(classifier, track):
                    self._report_track(track, confirmed, ts)

    # Vehicles smaller than this fraction of the frame width are looked at in the
    # main (HD) stream: 4x the pixels makes a van on the street recognisable.
    HD_FAR_FRACTION = 0.25
    HD_MIN_INTERVAL = 2.0  # seconds between HD grabs per camera (each costs ~0.6 CPU-seconds)

    def _check_in_hd_later(self, classifier, track, confirmed, ts: float, first: bool) -> bool:
        """Queue a type check away from the detection thread: on the HD frame for a far vehicle, and for any
        vehicle when the larger body-type model is in use (~0.75 s). False if not applicable/busy."""
        hd, worker = self.hd, self._detections
        if not hasattr(worker, "run_later"):
            return False
        body = getattr(classifier, "body", None)
        _, _, bw, bh = track.big_box
        now = time.time()
        far = (hd is not None and hd.running and max(bw, bh) < self.HD_FAR_FRACTION * track.big_frame.shape[1]
               and now - self._last_hd_grab >= self.HD_MIN_INTERVAL)
        if not far and not (body is not None and body.ready):
            return False
        track.type_pending = True

        def job() -> None:
            try:
                view = self._hd_view(track) if far else None
                newly_delivery = self._check_vehicle_type(classifier, track, view)
                if first or newly_delivery:
                    self._report_track(track, confirmed, ts)
            except Exception as e:
                app_logger.log("error", "hd_vehicle_check_failed", error_message=str(e),
                               camera_display=self.display_name, component="camera", action="hd_check")
                if first and not track.alerted:
                    self._report_track(track, confirmed, ts)  # never lose the alert itself
            finally:
                track.type_pending = False

        if not worker.run_later(job):
            track.type_pending = False
            return False
        if far:
            self._last_hd_grab = now
        return True

    def _hd_view(self, track) -> Optional[Tuple[np.ndarray, Tuple[int, int, int, int]]]:
        """(HD frame, vehicle box in it) for the track's closest sighting, or None."""
        big = self.hd.keyframe_near(track.big_ts) if self.hd is not None else None
        detector = getattr(self._detections, "detector", None)
        if big is None or detector is None:
            return None
        sub_h, sub_w = track.big_frame.shape[:2]
        hd_h, hd_w = big.shape[:2]
        sx, sy = hd_w / sub_w, hd_h / sub_h
        x, y, w, h = track.big_box
        cx, cy, bw, bh = (x + w / 2) * sx, (y + h / 2) * sy, w * sx, h * sy
        # The keyframe can be up to ~1 s away from the sighting, so search around it.
        rx0, rx1 = int(max(0, cx - 2.5 * bw)), int(min(hd_w, cx + 2.5 * bw))
        ry0, ry1 = int(max(0, cy - 1.5 * bh)), int(min(hd_h, cy + 1.5 * bh))
        region = big[ry0:ry1, rx0:rx1]
        if region.size == 0:
            return None
        found = [d for d in detector.detect(region, min_score=0.3) if d.group == "vehicle" and d.label != "bicycle"]

        def cost(d) -> float:
            dx = d.box[0] + d.box[2] / 2 + rx0 - cx
            dy = d.box[1] + d.box[3] / 2 + ry0 - cy
            size = abs(np.log(max(1, d.box[2] * d.box[3]) / max(1.0, bw * bh)))
            return (dx * dx + dy * dy) ** 0.5 / max(bw, bh) + size

        if not found:
            return None
        best = min(found, key=cost)
        if cost(best) > 3.0:
            return None  # probably a different vehicle
        bx, by, bw2, bh2 = best.box
        return big, (bx + rx0, by + ry0, bw2, bh2)

    # A parked car has left only once its spot looks empty this long, in this many frames in a row:
    # at night the detector misses the parked truck for a frame now and then, and the tracker hopped
    # onto the next car: "Alex's Truck is leaving" while it sat there (2026-10-27 19:32).
    LEAVE_EMPTY_SECONDS = 2.0
    LEAVE_EMPTY_FRAMES = 3

    @staticmethod
    def _spot_occupied(spot, detections) -> bool:
        """A car on the spot now, or someone standing in front of it."""
        from sentinel.engine.household import _covers, _iou

        return any(d.group == "vehicle" and _iou(d.box, spot.box) > 0.3 or
                   d.group == "person" and _covers(d.box, spot.box) for d in detections)

    def _watch_spots(self, presence, detections, frame: np.ndarray, ts: float) -> None:
        from sentinel.engine.household import _iou, spot_look

        for spot in presence.spots(self.host):
            if self._spot_occupied(spot, detections):
                spot.empty_since, spot.empty_frames = 0.0, 0
                spot.gone_frames, spot.gone_since = 0, 0.0
                if any(d.group == "vehicle" and _iou(d.box, spot.box) > 0.3 for d in detections):
                    spot.seen_look = spot_look(frame, spot.box)  # in this light, for still_parked
            else:
                spot.empty_since = spot.empty_since or ts
                spot.empty_frames += 1
                if presence.still_parked(frame, spot):
                    spot.gone_frames, spot.gone_since = 0, 0.0
                else:
                    spot.gone_frames += 1
                    spot.gone_since = spot.gone_since or ts

    def _parked_car_stays(self, presence, track, detections, frame: np.ndarray) -> bool:
        """Parking spots (from the once-a-minute driveway check) decide whether a parked car moved.
        Its box changing (doors opening, people loading it, the tracker hopping onto the next car)
        doesn't count; only its spot going empty does. True = say nothing (yet)."""
        from sentinel.engine.household import _iou

        spots = [p for p in presence.spots(self.host) if p.first_seen < track.first_seen - 5]
        if not spots:
            return False
        if any(self._spot_occupied(p, detections) for p in spots if _iou(p.box, track.box) >= 0.3):
            track.reported = False  # still on a parked car's spot: look again on the next detection
            return True
        home = max(spots, key=lambda p: _iou(p.box, track.boxes[0][1]))
        if _iou(home.box, track.boxes[0][1]) >= 0.3:  # it was the car parked there
            if (home.empty_frames < self.LEAVE_EMPTY_FRAMES
                    or track.last_seen - home.empty_since < self.LEAVE_EMPTY_SECONDS):
                track.reported = False  # its spot only just looked empty: make sure
                return True
            if (not track.vehicle_moved(frame.shape[1]) or home.gone_frames < self.LEAVE_EMPTY_FRAMES
                    or track.last_seen - home.gone_since < self.LEAVE_EMPTY_SECONDS):
                # The detector lost it, but its spot looked the same at least once in the last 2 seconds
                # (a strand across the lens spoils a frame now and then). Rain and a cobweb streaking across
                # the picture made "the Edge is leaving" six times in 15 minutes while it sat there, the
                # tracker hopping between parked cars looking like driving (2026-11-06 06:21).
                track.reported = False
                return True
            track.left_spot = True
            home.leaving_at = track.last_seen
            household = getattr(self._detections, "household", None)
            if home.vehicle_id is not None and household is not None:
                track.known_vehicle = household.vehicle(home.vehicle_id)  # named while it stood still
        return False

    def _light_for_cars(self, confirmed, frame: np.ndarray, in_zone) -> None:
        """A car moving here after dark: the camera's white light on, so its paint colour shows
        (in infrared the blue Edge and the grey Fusion look alike)."""
        lights = getattr(self._detections, "lights", None)
        if lights is None or not lights.available(self.host):
            return
        from sentinel.detection.vehicle_type import is_daylight
        from sentinel.engine.household import MIN_BOX_FRACTION

        h, w = frame.shape[:2]
        if any(t.group == "vehicle" and t.box[2] * t.box[3] >= MIN_BOX_FRACTION * w * h and in_zone(t.box)
               and t.vehicle_moved(w) and not self._still_on_its_spot(t, frame) for t in confirmed) \
                and not is_daylight(frame):
            lights.request(self.host)

    def _still_on_its_spot(self, track, frame: np.ndarray) -> bool:
        """A parked car whose box only jumps about (rain or a cobweb across the infrared picture): its spot
        still looks the same. The light it switched on hid the Civic from the driveway check for 8 minutes,
        which then said it had left (2026-11-06 06:28)."""
        from sentinel.engine.household import _iou

        presence = getattr(self._detections, "presence", None)
        return presence is not None and any(_iou(p.box, track.box) >= 0.3 and presence.still_parked(frame, p)
                                            for p in presence.spots(self.host))

    def _check_subject(self, checker, track) -> None:
        """CLIP second opinion on a person/animal track: relabel it (a "person" that's really a
        cat) or mark it as an object (a bin) so it never alerts."""
        track.subject_checked = True
        if checker is None:
            return
        try:
            verdict = checker.check(track.best_frame, track.best_box or track.box, track.group, track.best_score)
        except Exception as e:
            app_logger.log("error", "subject_check_failed", error_message=str(e), camera_display=self.display_name,
                           component="camera", action="subject_check")
            return
        if verdict is None or not verdict.kind:
            return
        app_logger.log("info", "subject_relabelled", camera_display=self.display_name, detector_label=track.label,
                       verdict=verdict.kind, probability=round(verdict.probs.get(verdict.kind, 0.0), 2),
                       component="camera", action="subject_check")
        if verdict.kind == "object":
            track.not_a_subject = True
            return
        track.detector_group = track.group
        track.label = verdict.kind
        track.group = "person" if verdict.kind == "person" else "animal"
        track.votes = {verdict.kind: 1e9}  # later detections keep the corrected label

    def _check_vehicle_type(self, classifier, track, view=None) -> bool:
        """Classify the track's closest view (HD if given); True if it just turned out to be a delivery."""
        from sentinel.detection.vehicle_type import crop_for_clip, is_greyscale

        frame, box = view if view is not None else (track.big_frame, track.big_box)
        try:
            embedding = classifier.embed(crop_for_clip(frame, box))
            vt = classifier.classify(frame, box, embedding)
            household = getattr(self._detections, "household", None)
            if household is not None and track.known_vehicle is None:
                from sentinel.engine.household import crop_colour

                presence = getattr(self._detections, "presence", None)
                parked = presence.home_ids() if presence is not None else ()  # it isn't one of those
                lights = getattr(self._detections, "lights", None)
                lit = lights is not None and lights.is_on(self.host)
                vehicle_id, _ = household.identify(household.look(frame, box, embedding), is_greyscale(frame),
                                                   exclude=parked,
                                                   colour=crop_colour(frame, box, lit), lit=lit)
                if vehicle_id is not None:
                    track.known_vehicle = household.vehicle(vehicle_id)
            if vt is not None and vt.delivery and track.known_vehicle is not None:
                vt = None  # one of the family's cars, not an Amazon van
            if vt is not None and vt.key == "tractor" and track.known_vehicle is None and household is not None:
                # Tractors all look alike to the car fingerprints: a tractor is the family's own, if they have one
                own = [v for v in household.vehicles() if v.kind == "tractor"]
                if len(own) == 1:
                    track.known_vehicle = own[0]
        except Exception as e:  # never let the classifier break detection
            app_logger.log("error", "vehicle_classifier_failed", error_message=str(e),
                           camera_display=self.display_name, component="camera", action="classify")
            vt = None
        track.type_checks += 1
        track.type_checked_area = track.big_box[2] * track.big_box[3]
        if view is not None:
            track.hd_view = view
        if vt is None:
            return False
        newly_delivery = vt.delivery and not (track.vehicle_type and track.vehicle_type.delivery)
        track.vehicle_type = vt
        if vt.delivery and self.detector.recording:
            self._clip_labels.add("delivery")
        return newly_delivery and track.alerted

    def _report_track(self, track, confirmed, ts: float) -> None:
        from sentinel.engine.objects import ObjectEvent, companions, describe

        source = track.best_frame
        h, w = source.shape[:2]
        x, y, bw, bh = track.best_box or track.box
        zone = self.zone_name_at((x + bw // 2, y + bh), w, h)
        others = companions(track, confirmed)
        vt = track.vehicle_type
        tag = vt.phrase if vt is not None and vt.delivery else track.label
        if track.hd_view is not None:
            snapshot, (x, y, bw, bh) = zoomed_view(*track.hd_view)  # far away: send the HD close-up
        else:
            snapshot = source.copy()
        cv2.rectangle(snapshot, (x, y), (x + bw, y + bh), (0, 200, 255), 2)
        cv2.putText(snapshot, tag, (x, max(12, y - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 200, 255), 2)
        event = ObjectEvent(
            camera_key=self.host,
            camera_name=self.display_name,
            track=track,
            zone_name=zone,
            description=describe(track, self.display_name, zone, source, w, others),
            snapshot=snapshot,
            timestamp=ts,
        )
        track.alerted = True
        self.detector.note_subject(track.box, w, h)
        if self.detector.recording:
            self._clip_labels.add(track.label)
            if vt is not None and vt.delivery:
                self._clip_labels.add("delivery")
        if self._on_object is not None:
            self._on_object(self, event)

    def _start_requested_clip(self, frame: Optional[np.ndarray]) -> None:
        with self._lock:
            if not self._pending_clip_chats or frame is None:
                return
            if self.detector.recording or not self.detector.recording_enabled:
                return  # wait for the current clip to finish (or recording to be enabled)
            self._clip_chats = self._pending_clip_chats
            self._pending_clip_chats = []
        h, w = frame.shape[:2]
        with self.detector._lock:
            self.detector.start_recording((w, h), reason=CLIP_REQUEST_REASON)

    def has_pending_clip_request(self) -> bool:
        with self._lock:
            return bool(self._pending_clip_chats)

    def _publish(self, annotated: np.ndarray, raw: Optional[np.ndarray]) -> None:
        if self._broker is None:
            return
        web = self._settings().get("web", {})
        max_fps = max(1, int(web.get("max_fps", 10)))
        now = time.time()
        if now - self._last_publish < 1.0 / max_fps:
            return
        self._last_publish = now
        if web.get("published_frame", "overlay") == "raw" and raw is not None:
            frame = raw
        elif web.get("show_zones", True):
            frame = draw_zones_and_lines(annotated, self.profile)
        else:
            frame = annotated  # zones still apply; they just aren't drawn
        self._broker.publish(
            self.camera_id,
            self.display_name,
            frame,
            jpeg_quality=int(web.get("jpeg_quality", 80)),
        )

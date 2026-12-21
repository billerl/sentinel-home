"""
Motion detection functionality for Sentinel Home.
"""

import os
import cv2
import numpy as np
import time
import threading
from typing import Tuple, List, Optional, Union, Dict, Any
from sentinel.detection.nuisance import NuisanceMap
from sentinel.logging_utils import app_logger, redact

# Import the constants
from sentinel.constants import (
    HISTORY_LENGTH,
    VAR_THRESHOLD,
    DETECT_SHADOWS,
    MIN_CONTOUR_AREA,
    VIDEO_DIR,
    RECORDING_DURATION,
    RECORDING_FPS,
    VIDEO_CODEC,
    MOTION_COOLDOWN,
    CAPTURE_DIR,
    DEFAULT_ACTIVE_ZONES,
    DEFAULT_ENTRY_LINES,
    DEFAULT_ENTRY_DIRECTION,
    MAX_CONSECUTIVE_READ_FAILURES,
)

CAMERA_OPEN_TIMEOUT_MS = 15000
CAMERA_READ_TIMEOUT_MS = 10000
# A camera sending frames faster than they're processed (its frame rate above Settings > Processing rate) used to
# fall further and further behind: OpenCV keeps every frame. When the stream's own clock says the picture is more
# than CATCH_UP_LAG behind real time, queued frames are skipped until it's within CAUGHT_UP_LAG (bug hunt 2026-11-13)
CATCH_UP_LAG = 1.0
CAUGHT_UP_LAG = 0.25
CATCH_UP_MAX = 300  # frames skipped at most in one go
LIVE_CHECK_FRAMES = 5  # skipped frames that arrive in real time = the picture is live (a drifting camera clock)


class MotionDetector:
    """Handles camera access and motion detection."""

    def __init__(self):
        """Initialize the motion detector."""
        # Reentrant: the read-error path calls stop_camera() while holding it.
        self._lock = threading.RLock()
        self.cap = None
        self.camera_index: Union[int, str] = 0
        self.feed_active = False
        self.min_contour_area = MIN_CONTOUR_AREA
        self.var_threshold = VAR_THRESHOLD
        self.fgbg = cv2.createBackgroundSubtractorMOG2(
            history=HISTORY_LENGTH,
            varThreshold=VAR_THRESHOLD,
            detectShadows=DETECT_SHADOWS
        )
        # Video recording properties
        self.video_writer = None
        self.recording = False
        self.recording_enabled = True  # Add this line
        self.recording_start_time = 0
        self.last_motion_time = 0
        self.frames_recorded = 0
        # Frames per second actually written; updated from the camera on connect so
        # clips play back at real speed (a 12 fps substream labelled 15 fps played fast).
        self.recording_fps = float(RECORDING_FPS)
        self.recording_target_frames = int(RECORDING_DURATION * self.recording_fps)
        # Held around cap.read() so a camera is never released mid-read.
        self._read_lock = threading.Lock()
        self.current_video_path: Optional[str] = None
        self.last_completed_video_path: Optional[str] = None
        self.current_recording_reason: str = "motion"
        self.last_completed_video_reason: str = "motion"
        self.motion_cooldown = MOTION_COOLDOWN

        # Optional recording index (sentinel.recordings.RecordingStore) and camera identity
        self.recording_store = None
        # (start_ts, end_ts, recording_id) of the most recently indexed clip
        self.last_completed_span: Optional[Tuple[float, float, Optional[int]]] = None
        self.camera_key = "camera"
        self.camera_name = "Camera"

        # Zone and line based alert gating
        self.active_zones = DEFAULT_ACTIVE_ZONES.copy()
        self.entry_lines = DEFAULT_ENTRY_LINES.copy()
        self.entry_direction = DEFAULT_ENTRY_DIRECTION
        self.night_bug_filter_enabled = True
        self.night_bug_start_hour = 20
        self.night_bug_end_hour = 6

        # Motion quality filters
        self.min_motion_frames = 3  # consecutive frames with motion before triggering
        self.motion_streak = 0
        # Like motion_streak, but also counting motion in muted spots (the object detector
        # still looks at those frames).
        self.activity_streak = 0
        # Spots where motion never stops (a web swinging in front of the lens) don't start recordings.
        self.nuisance = NuisanceMap()
        self._muted_logged = False
        self.global_change_ratio = 0.45  # more foreground than this = lighting change
        self.zone_overlap_ratio = 0.3
        self._zone_mask_key = None
        self._zone_mask_cache: Optional[np.ndarray] = None
        self._dilate_kernel = np.ones((3, 3), np.uint8)
        # Analyse motion at reduced size (boxes/areas are scaled back to full frame).
        # 320 px wide is plenty for motion blobs and ~4x cheaper than 640.
        self.analysis_width = 320

        # Lightweight centroid tracking for line crossing
        self.tracks: Dict[int, Dict[str, Any]] = {}
        self.next_track_id = 1
        self.track_ttl_seconds = 1.2
        self.track_match_distance_px = 80.0

        # Reconnect/read-failure support
        self.consecutive_read_failures = 0
        self.max_consecutive_read_failures = MAX_CONSECUTIVE_READ_FAILURES
        self.last_raw_frame = None
        self.last_error_message: Optional[str] = None
        # Match UI "Camera View" so zone/line clicks align with motion gating.
        self.cam_orientation: str = "horizontal"

        # Create video directory if it doesn't exist
        if not os.path.exists(VIDEO_DIR):
            os.makedirs(VIDEO_DIR)

    def set_recording_identity(self, recording_store, camera_key: str, camera_name: str) -> None:
        """Name clips after this camera and index them in ``recording_store``."""
        self.recording_store = recording_store
        self.camera_key = camera_key or "camera"
        self.camera_name = camera_name or self.camera_key

    def set_recording_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.recording_enabled = bool(enabled)

    def set_min_contour_area(self, area: int) -> None:
        with self._lock:
            self.min_contour_area = int(area)

    def set_motion_cooldown(self, cooldown: float) -> None:
        with self._lock:
            self.motion_cooldown = float(cooldown)

    def set_active_zones(self, zones: List[List[List[float]]]) -> None:
        with self._lock:
            self.active_zones = zones or []
            self._zone_mask_key = None

    def set_entry_lines(self, lines: List[List[List[float]]]) -> None:
        with self._lock:
            self.entry_lines = lines or []

    def set_entry_direction(self, direction: str) -> None:
        with self._lock:
            if direction in ("outside_to_inside", "inside_to_outside", "both"):
                self.entry_direction = direction

    def set_night_bug_filter(self, enabled: bool, start_hour: int, end_hour: int) -> None:
        """Update night bug filter schedule settings."""
        with self._lock:
            self.night_bug_filter_enabled = bool(enabled)
            self.night_bug_start_hour = max(0, min(23, int(start_hour)))
            self.night_bug_end_hour = max(0, min(23, int(end_hour)))

    def set_cam_orientation(self, orientation: str) -> None:
        """horizontal | vertical — vertical matches UI rotate before zones/lines."""
        orient = "vertical" if orientation == "vertical" else "horizontal"
        with self._lock:
            if orient == getattr(self, "cam_orientation", "horizontal"):
                return
            self.cam_orientation = orient
            # Frame size changes; reset background model so motion mask stays sane.
            self.fgbg = cv2.createBackgroundSubtractorMOG2(
                history=HISTORY_LENGTH,
                varThreshold=self.var_threshold,
                detectShadows=DETECT_SHADOWS,
            )

    def get_last_raw_frame(self) -> Optional[np.ndarray]:
        """Return the latest unannotated frame."""
        if self.last_raw_frame is None:
            return None
        return self.last_raw_frame.copy()

    def consume_last_completed_video_path(self) -> Optional[str]:
        """Return and clear the most recently completed recording path."""
        path = self.last_completed_video_path
        self.last_completed_video_path = None
        return path

    def consume_last_completed_recording(self) -> Tuple[Optional[str], str]:
        """Return and clear completed recording path plus reason."""
        path = self.last_completed_video_path
        reason = self.last_completed_video_reason
        self.last_completed_video_path = None
        self.last_completed_video_reason = "motion"
        return path, reason

    def start_recording(self, frame_size, reason: str = "motion"):
        """
        Start recording a video clip.

        Args:
            frame_size: Tuple of (width, height) for the video frames
        """
        # Only start if not already recording
        if self.recording:
            return

        try:
            start_ts = time.time()
            if self.recording_store is not None:
                video_path = self.recording_store.new_clip_path(self.camera_key, start_ts)
            else:
                timestamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(start_ts))
                video_path = os.path.join(VIDEO_DIR, f"motion_{timestamp}.avi")

            # Get the four-character code for the video codec
            fourcc = cv2.VideoWriter_fourcc(*VIDEO_CODEC)

            # Create video writer
            self.video_writer = cv2.VideoWriter(
                video_path, fourcc, self.recording_fps, frame_size, True  # isColor
            )

            self.recording = True
            self.recording_start_time = start_ts
            self.frames_recorded = 0
            self.current_video_path = video_path
            self.current_recording_reason = reason

            print(f"Started recording: {video_path}")
            return video_path
        except Exception as e:
            print(f"Error starting recording: {e}")
            self.recording = False
            self.video_writer = None
            return None

    def stop_recording(self):
        """Stop the current video recording."""
        if not self.recording or self.video_writer is None:
            return

        try:
            # Release the video writer
            self.video_writer.release()
            self.video_writer = None
            self.recording = False
            if self.current_video_path:
                self.last_completed_video_path = self.current_video_path
                self.last_completed_video_reason = self.current_recording_reason
                self._index_completed_recording(self.current_video_path)
            self.current_video_path = None
            self.current_recording_reason = "motion"

            duration = time.time() - self.recording_start_time
            print(
                f"Stopped recording. Duration: {duration:.2f}s, Frames: {self.frames_recorded}"
            )

            return True
        except Exception as e:
            print(f"Error stopping recording: {e}")
            self.video_writer = None
            self.recording = False
            self.current_video_path = None
            self.current_recording_reason = "motion"
            return False

    def _index_completed_recording(self, video_path: str) -> None:
        if self.recording_store is None:
            return
        try:
            end_ts = time.time()
            self.last_completed_span = (self.recording_start_time, end_ts, None)
            record_id = self.recording_store.add_recording(
                video_path,
                self.camera_key,
                self.camera_name,
                self.recording_start_time,
                end_ts,
                self.current_recording_reason,
            )
            self.last_completed_span = (self.recording_start_time, end_ts, record_id)
        except Exception as e:
            app_logger.log(
                "error",
                "recording_index_failed",
                video_path=video_path,
                error_message=str(e),
                component="motion_detector",
                action="stop_recording",
            )

    def write_frame(self, frame):
        """
        Write a frame to the current video recording.

        Args:
            frame: The frame to write to the video

        Returns:
            True if the frame was written, False otherwise
        """
        if not self.recording or self.video_writer is None:
            return False

        try:
            self.video_writer.write(frame)
            self.frames_recorded += 1

            # Stop based on target frame count so output clip duration is stable.
            if self.frames_recorded >= self.recording_target_frames:
                self.stop_recording()

            return True
        except Exception as e:
            print(f"Error writing frame: {e}")
            return False

    def check_recording_status(self, motion_detected, frame):
        """
        Check if recording should start, continue, or stop based on motion detection.
        
        Args:
            motion_detected: Whether motion was detected in the current frame
            frame: The current frame
            
        Returns:
            Tuple of (recording_status, video_path)
            recording_status can be: "started", "recording", "stopped", or None
        """
        current_time = time.time()
        
        # If recording is disabled, stop any ongoing recording and return
        if not self.recording_enabled and self.recording:
            self.stop_recording()
            return "stopped", None
        elif not self.recording_enabled:
            return None, None
        
        # If motion detected and not recording, start recording
        if motion_detected and not self.recording:
            # Check cooldown period
            if (current_time - self.last_motion_time) >= self.motion_cooldown:
                self.last_motion_time = current_time
                
                # Get frame dimensions
                height, width = frame.shape[:2]
                
                # Start recording
                video_path = self.start_recording((width, height))
                if video_path:
                    return "started", video_path
        
        # If recording, write the frame
        if self.recording:
            self.write_frame(frame)
            
            # If motion detected, update the last motion time
            if motion_detected:
                self.last_motion_time = current_time
                
            return "recording", None
            
        return None, None

    def start_camera(
        self,
        camera_index: Union[int, str],
        target_fps: Optional[int] = None,
    ) -> bool:
        """
        Start the camera at the specified index.

        Args:
            camera_index: Index of the camera to use
            target_fps: Requested capture rate (best-effort; reduces work when honored)

        Returns:
            True if camera started successfully, False otherwise
        """
        with self._lock:
            if self.feed_active:
                if self.cap:
                    self.cap.release()
                    self.cap = None

            try:
                self.camera_index = camera_index
                print(f"[Connect] Attempting camera source: {redact(str(camera_index))}")
                app_logger.log(
                    "info",
                    "camera_connect_attempt",
                    camera_id=str(camera_index),
                    camera_source=str(camera_index),
                    component="motion_detector",
                    action="start_camera",
                )
                if isinstance(camera_index, int):
                    self.cap = cv2.VideoCapture(camera_index, cv2.CAP_V4L2)
                else:
                    # Bounded open/read so an unresponsive camera can't hang this
                    # camera's thread forever (the pipeline will retry instead).
                    self.cap = cv2.VideoCapture(
                        camera_index,
                        cv2.CAP_FFMPEG,
                        [
                            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, CAMERA_OPEN_TIMEOUT_MS,
                            cv2.CAP_PROP_READ_TIMEOUT_MSEC, CAMERA_READ_TIMEOUT_MS,
                        ],
                    )
                self._stream_ref = None  # (wall time, stream ms) of the first frame: how far behind the picture is
                self._stream_pos = -1.0
                self._stream_moves = False  # the stream's clock has advanced at least once (some don't report one)
                if not self.cap.isOpened():
                    raise RuntimeError(f"Failed to open camera {camera_index}")

                # Increase buffer size to handle network jitters (especially for high-FPS or 4K)
                try:
                    self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 5)
                except Exception:
                    pass

                if target_fps is not None and target_fps > 0:
                    try:
                        self.cap.set(cv2.CAP_PROP_FPS, float(target_fps))
                    except Exception:
                        pass
                self._update_recording_fps(target_fps)

                # Verify we can actually read frames (isOpened alone is not enough)
                if not self.cap.grab():
                    raise RuntimeError(f"Camera {camera_index} opened but cannot grab frames")

                self.feed_active = True
                self.consecutive_read_failures = 0
                self.last_error_message = None
                print(f"[Connect] Camera connected successfully: {redact(str(camera_index))}")
                app_logger.log(
                    "info",
                    "camera_connect_success",
                    camera_id=str(camera_index),
                    camera_source=str(camera_index),
                    component="motion_detector",
                    action="start_camera",
                )
                return True
            except Exception as e:
                print(f"Error starting camera: {redact(str(e))}")
                self.last_error_message = str(e)
                app_logger.log(
                    "error",
                    "camera_connect_error",
                    camera_id=str(camera_index),
                    camera_source=str(camera_index),
                    component="motion_detector",
                    action="start_camera",
                    error_message=str(e),
                )
                if self.cap:
                    self.cap.release()
                    self.cap = None
                self.feed_active = False
                return False

    def _update_recording_fps(self, target_fps: Optional[int]) -> None:
        """Record at the rate frames really arrive: camera fps, capped by the loop rate."""
        try:
            source_fps = float(self.cap.get(cv2.CAP_PROP_FPS)) if self.cap else 0.0
        except Exception:
            source_fps = 0.0
        if not (1.0 <= source_fps <= 60.0):
            source_fps = float(RECORDING_FPS)
        if target_fps:
            source_fps = min(source_fps, float(target_fps))
        self.recording_fps = source_fps
        self.recording_target_frames = max(1, int(round(RECORDING_DURATION * source_fps)))

    def stop_camera(self) -> None:
        """Stop the camera, finalizing any clip in progress.

        The capture is released on a helper thread once any in-flight
        ``cap.read()`` returns, so callers (the UI thread) never block on a hung
        RTSP read and OpenCV never frees a capture that is still being read.
        """
        with self._lock:
            self.feed_active = False
            if self.recording:
                self.stop_recording()
            cap, self.cap = self.cap, None
            self.consecutive_read_failures = 0
            self.tracks = {}
        if cap is not None:
            def _release() -> None:
                with self._read_lock:
                    cap.release()

            if self._read_lock.acquire(blocking=False):
                try:
                    cap.release()
                finally:
                    self._read_lock.release()
            else:
                threading.Thread(target=_release, name="cap-release", daemon=True).start()

    def update_var_threshold(self, value):
        """Update the variance threshold and recreate the background subtractor."""
        with self._lock:
            self.var_threshold = value
            self.fgbg = cv2.createBackgroundSubtractorMOG2(
                history=HISTORY_LENGTH,
                varThreshold=self.var_threshold,
                detectShadows=DETECT_SHADOWS
            )

    def _denormalize_points(
        self,
        points: List[List[float]],
        width: int,
        height: int,
    ) -> np.ndarray:
        pts = []
        for p in points:
            if len(p) != 2:
                continue
            x = int(float(p[0]) * width)
            y = int(float(p[1]) * height)
            pts.append([x, y])
        return np.array(pts, dtype=np.int32) if pts else np.empty((0, 2), dtype=np.int32)

    def _point_in_active_zone(self, point: Tuple[int, int], width: int, height: int) -> bool:
        if not self.active_zones:
            return True
        for zone in self.active_zones:
            poly = self._denormalize_points(zone, width, height)
            if len(poly) >= 3 and cv2.pointPolygonTest(poly, point, False) >= 0:
                return True
        return False

    def _zone_mask(self, width: int, height: int) -> Optional[np.ndarray]:
        """Filled mask of all active zones at this frame size (cached)."""
        key = (width, height, id(self.active_zones))
        if self._zone_mask_key != key:
            mask = np.zeros((height, width), dtype=np.uint8)
            for zone in self.active_zones:
                poly = self._denormalize_points(zone, width, height)
                if len(poly) >= 3:
                    cv2.fillPoly(mask, [poly], 255)
            self._zone_mask_key = key
            self._zone_mask_cache = mask
        return self._zone_mask_cache

    def _box_in_active_zone(self, x: int, y: int, w: int, h: int, width: int, height: int) -> bool:
        """Box counts as in-zone if its ground point (bottom-centre) is inside a zone
        or enough of the box overlaps the zones."""
        if not self.active_zones:
            return True
        mask = self._zone_mask(width, height)
        foot_x = min(width - 1, max(0, x + w // 2))
        foot_y = min(height - 1, max(0, y + h - 1))
        if mask[foot_y, foot_x]:
            return True
        overlap = cv2.countNonZero(mask[y:y + h, x:x + w]) / float(max(1, w * h))
        return overlap >= self.zone_overlap_ratio

    @staticmethod
    def _line_side(
        point: Tuple[int, int],
        line_p1: Tuple[int, int],
        line_p2: Tuple[int, int],
    ) -> float:
        return (
            (line_p2[0] - line_p1[0]) * (point[1] - line_p1[1])
            - (line_p2[1] - line_p1[1]) * (point[0] - line_p1[0])
        )

    @staticmethod
    def _orientation(a: Tuple[int, int], b: Tuple[int, int], c: Tuple[int, int]) -> int:
        """Return orientation of ordered triplet (a,b,c): 0 collinear, 1 cw, 2 ccw."""
        val = (b[1] - a[1]) * (c[0] - b[0]) - (b[0] - a[0]) * (c[1] - b[1])
        if val == 0:
            return 0
        return 1 if val > 0 else 2

    @staticmethod
    def _on_segment(a: Tuple[int, int], b: Tuple[int, int], c: Tuple[int, int]) -> bool:
        """Return True when point b lies on segment ac."""
        return (
            min(a[0], c[0]) <= b[0] <= max(a[0], c[0])
            and min(a[1], c[1]) <= b[1] <= max(a[1], c[1])
        )

    def _segments_intersect(
        self,
        p1: Tuple[int, int],
        p2: Tuple[int, int],
        q1: Tuple[int, int],
        q2: Tuple[int, int],
    ) -> bool:
        """Return True when segment p1p2 intersects segment q1q2."""
        o1 = self._orientation(p1, p2, q1)
        o2 = self._orientation(p1, p2, q2)
        o3 = self._orientation(q1, q2, p1)
        o4 = self._orientation(q1, q2, p2)

        if o1 != o2 and o3 != o4:
            return True

        if o1 == 0 and self._on_segment(p1, q1, p2):
            return True
        if o2 == 0 and self._on_segment(p1, q2, p2):
            return True
        if o3 == 0 and self._on_segment(q1, p1, q2):
            return True
        if o4 == 0 and self._on_segment(q1, p2, q2):
            return True
        return False

    def _crossing_allowed(self, previous_side: float, current_side: float) -> bool:
        if previous_side == 0 or current_side == 0:
            return False
        if previous_side * current_side >= 0:
            return False
        if self.entry_direction == "both":
            return True
        # "outside_to_inside" means positive -> negative crossing.
        if self.entry_direction == "outside_to_inside":
            return previous_side > 0 and current_side < 0
        return previous_side < 0 and current_side > 0

    def note_subject(self, box: Tuple[int, int, int, int], frame_w: int, frame_h: int) -> None:
        """The object detector saw something real here: unmute the spot and make sure it's recorded."""
        with self._lock:
            self.nuisance.clear(box, frame_w, frame_h)
            if self.recording_enabled and not self.recording and self.feed_active:
                self.last_motion_time = time.time()
                self.start_recording((frame_w, frame_h))

    def _cleanup_old_tracks(self) -> None:
        now = time.time()
        stale = [
            track_id
            for track_id, data in self.tracks.items()
            if (now - data["last_seen"]) > self.track_ttl_seconds
        ]
        for track_id in stale:
            self.tracks.pop(track_id, None)

    def _assign_track(self, centroid: Tuple[int, int]) -> int:
        best_id = None
        best_dist = self.track_match_distance_px
        for track_id, data in self.tracks.items():
            prev = data["centroid"]
            dist = float(np.hypot(prev[0] - centroid[0], prev[1] - centroid[1]))
            if dist < best_dist:
                best_dist = dist
                best_id = track_id

        if best_id is None:
            best_id = self.next_track_id
            self.next_track_id += 1
            now = time.time()
            self.tracks[best_id] = {
                "centroid": centroid,
                "previous_centroid": centroid,
                "last_seen": now,
                "created_at": now,
                "line_sides": {},
            }
            return best_id

        previous = self.tracks[best_id]["centroid"]
        self.tracks[best_id]["previous_centroid"] = previous
        self.tracks[best_id]["centroid"] = centroid
        self.tracks[best_id]["last_seen"] = time.time()
        return best_id

    def _night_bug_filter_active(self) -> bool:
        """Return True when night bug filter is enabled and schedule is active."""
        if not self.night_bug_filter_enabled:
            return False
        now_hour = time.localtime().tm_hour
        start = self.night_bug_start_hour
        end = self.night_bug_end_hour
        if start == end:
            return True
        if start < end:
            return start <= now_hour < end
        return now_hour >= start or now_hour < end

    def _is_bug_like_motion(
        self,
        contour_area: float,
        track_id: int,
        centroid: Tuple[int, int],
        frame_w: int,
        frame_h: int,
    ) -> bool:
        """
        Balanced nighttime insect suppression.

        Treat motion as bug-like when most traits match:
        tiny, short-lived, fast darting, and edge-near.
        """
        frame_area = float(max(1, frame_w * frame_h))
        area_ratio = contour_area / frame_area
        tiny = area_ratio < 0.004

        track = self.tracks.get(track_id, {})
        age_seconds = max(0.0, time.time() - float(track.get("created_at", time.time())))
        short_lived = age_seconds < 1.4

        prev = track.get("previous_centroid", centroid)
        speed_px = float(np.hypot(centroid[0] - prev[0], centroid[1] - prev[1]))
        fast = speed_px > 30.0

        edge_margin_x = int(frame_w * 0.12)
        edge_margin_y = int(frame_h * 0.12)
        edge_near = (
            centroid[0] <= edge_margin_x
            or centroid[0] >= (frame_w - edge_margin_x)
            or centroid[1] <= edge_margin_y
            or centroid[1] >= (frame_h - edge_margin_y)
        )

        score = int(tiny) + int(short_lived) + int(fast) + int(edge_near)
        return score >= 3

    def _line_crossed_for_track(
        self,
        track_id: int,
        centroid: Tuple[int, int],
        width: int,
        height: int,
    ) -> bool:
        if not self.entry_lines:
            return False

        track = self.tracks.get(track_id)
        if not track:
            return False

        sides = track.setdefault("line_sides", {})
        previous_centroid = track.get("previous_centroid", centroid)
        crossed = False
        for idx, line in enumerate(self.entry_lines):
            if len(line) != 2:
                continue
            p1 = (int(float(line[0][0]) * width), int(float(line[0][1]) * height))
            p2 = (int(float(line[1][0]) * width), int(float(line[1][1]) * height))
            current_side = self._line_side(centroid, p1, p2)
            previous_side = sides.get(idx)
            sides[idx] = current_side
            if previous_side is None:
                continue
            if not self._segments_intersect(previous_centroid, centroid, p1, p2):
                continue
            if self._crossing_allowed(previous_side, current_side):
                crossed = True
        return crossed

    def _note_stream_position(self, cap) -> None:
        """Remember where in the stream the last frame was, against real time (see CATCH_UP_LAG)."""
        try:
            pos = float(cap.get(cv2.CAP_PROP_POS_MSEC))
        except Exception:  # (best effort: never in the way of reading frames)
            return
        if not pos == pos or pos < 0:  # (NaN or nothing reported)
            return
        now = time.monotonic()
        ref = getattr(self, "_stream_ref", None)
        last = getattr(self, "_stream_pos", -1.0)
        if ref is None or pos < last - 1000 or (now - ref[0]) - (pos - ref[1]) / 1000.0 < -2.0:
            self._stream_ref = (now, pos)  # first frame, or the stream's clock jumped: start measuring again
        elif pos > last:
            self._stream_moves = True
        self._stream_pos = pos

    def _catch_up(self, cap) -> None:
        """Skip queued frames when the picture has fallen behind real time (see CATCH_UP_LAG)."""
        ref = getattr(self, "_stream_ref", None)
        if ref is None or not getattr(self, "_stream_moves", False):
            return
        lag = (time.monotonic() - ref[0]) - (self._stream_pos - ref[1]) / 1000.0
        if lag <= CATCH_UP_LAG:
            return
        skipped = 0
        started, start_pos, live = time.monotonic(), self._stream_pos, False
        while skipped < CATCH_UP_MAX and lag > CAUGHT_UP_LAG:
            if not cap.grab():
                break
            skipped += 1
            try:
                pos = float(cap.get(cv2.CAP_PROP_POS_MSEC))
            except Exception:  # (best effort: never in the way of reading frames)
                break
            if not pos == pos or pos < self._stream_pos:
                break
            self._stream_pos = pos
            now = time.monotonic()
            lag = (now - ref[0]) - (pos - ref[1]) / 1000.0
            if skipped >= LIVE_CHECK_FRAMES and now - started >= 0.5 * (pos - start_pos) / 1000.0:
                # Queued frames come at once; these came at the camera's own pace, so this IS the live picture and
                # the "lag" is the camera's clock drifting from ours (Back Yard, 2026-12-20: ~1 s a day; every
                # catch-up then waited 25 s for 300 live frames). Measure again from here.
                self._stream_ref = (now, pos)
                live = True
                break
        now = time.monotonic()
        if live:
            if now - getattr(self, "_drift_logged", -1e9) >= 3600:  # (said at most once an hour)
                self._drift_logged = now
                app_logger.log("info", "camera_clock_drift", camera_display=getattr(self, "camera_name", None),
                               drift_s=round(lag, 2), component="motion_detector", action="read")
            return
        if skipped and now - getattr(self, "_caught_up_logged", -1e9) >= 600:  # (said at most every 10 minutes)
            self._caught_up_logged = now
            app_logger.log("info", "camera_caught_up", camera_display=getattr(self, "camera_name", None),
                           skipped_frames=skipped, lag_s=round(lag, 2), component="motion_detector", action="read")

    def detect_motion(self) -> Tuple[Optional[np.ndarray], Optional[np.ndarray], List[Tuple[int, int, int, int]], bool, Optional[str]]:
        """
        Capture a frame and detect motion.

        Returns:
            Tuple containing:
            - The processed/annotated frame (or None if no frame could be captured)
            - The raw original frame (or None)
            - List of motion rectangles (x, y, w, h)
            - Boolean indicating if gated motion was detected
            - Recording status message (or None if not recording)
        """
        with self._lock:
            if not self.feed_active or not self.cap or not self.cap.isOpened():
                return None, None, [], False, None
            cap = self.cap

        try:
            # Perform blocking network I/O WITHOUT the main lock
            with self._read_lock:
                if not self.feed_active:
                    return None, None, [], False, None
                self._catch_up(cap)
                ret, frame = cap.read()
                if ret:
                    self._note_stream_position(cap)
            
            # Re-acquire lock for the heavy lifting and shared state access
            with self._lock:
                if not ret:
                    raise RuntimeError("Failed to read frame from camera")
                self.consecutive_read_failures = 0

                raw_frame = frame
                self.last_raw_frame = raw_frame
                annotated = frame.copy()
                frame_h, frame_w = frame.shape[:2]

                # Process frame for motion detection (at analysis_width)
                scale = 1.0
                small = frame
                if frame_w > self.analysis_width:
                    scale = frame_w / float(self.analysis_width)
                    small = cv2.resize(
                        frame,
                        (self.analysis_width, max(1, int(round(frame_h / scale)))),
                        interpolation=cv2.INTER_AREA,
                    )
                area_scale = scale * scale
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                blurred = cv2.GaussianBlur(gray, (11, 11), 0)
                fgmask = self.fgbg.apply(blurred)
                # MOG2 marks shadow pixels 127; keep only real foreground (255) so
                # moving shadows from clouds and trees don't count as motion.
                _, fgmask = cv2.threshold(fgmask, 200, 255, cv2.THRESH_BINARY)

                contours = []
                fg_ratio = cv2.countNonZero(fgmask) / float(max(1, fgmask.shape[0] * fgmask.shape[1]))
                if fg_ratio < self.global_change_ratio:
                    fgmask = cv2.dilate(fgmask, self._dilate_kernel, iterations=2)
                    contours, _ = cv2.findContours(
                        fgmask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
                    )
                # else: most of the scene changed at once (cloud, IR switch,
                # headlights sweeping) - that is lighting, not an object.

                candidate_rects = []
                for contour in contours:
                    contour_area = cv2.contourArea(contour) * area_scale
                    if contour_area < self.min_contour_area:
                        continue

                    (x, y, w, h) = cv2.boundingRect(contour)
                    x, y = int(x * scale), int(y * scale)
                    w, h = int(round(w * scale)), int(round(h * scale))
                    centroid = (x + w // 2, y + h // 2)
                    in_active_zone = self._box_in_active_zone(x, y, w, h, frame_w, frame_h)

                    track_id = self._assign_track(centroid)
                    if self._night_bug_filter_active() and self._is_bug_like_motion(
                        contour_area,
                        track_id,
                        centroid,
                        frame_w,
                        frame_h,
                    ):
                        continue
                    crossed_line = self._line_crossed_for_track(
                        track_id, centroid, frame_w, frame_h
                    )
                    has_zones = bool(self.active_zones)
                    has_lines = bool(self.entry_lines)
                    if not has_zones and not has_lines:
                        should_trigger = True
                    elif has_zones and has_lines:
                        should_trigger = in_active_zone or crossed_line
                    elif has_zones:
                        should_trigger = in_active_zone
                    else:
                        should_trigger = crossed_line
                    if should_trigger:
                        candidate_rects.append((x, y, w, h))

                self._cleanup_old_tracks()

                self.nuisance.observe(candidate_rects, frame_w, frame_h)
                self.activity_streak = self.activity_streak + 1 if candidate_rects else 0
                muted = [r for r in candidate_rects if self.nuisance.is_muted(r, frame_w, frame_h)]
                if muted:
                    candidate_rects = [r for r in candidate_rects if r not in muted]
                    if not self._muted_logged:
                        self._muted_logged = True
                        app_logger.log("info", "motion_spot_muted", camera_display=self.camera_name,
                                       component="motion_detector", action="detect_motion",
                                       cells=len(self.nuisance.muted_cells()))
                elif self._muted_logged and not self.nuisance.muted_cells():
                    self._muted_logged = False

                # Persistence: a single noisy frame (rain drop, insect flash) is not
                # enough; require motion in several consecutive frames.
                self.motion_streak = self.motion_streak + 1 if candidate_rects else 0
                gated_motion_detected = self.motion_streak >= self.min_motion_frames
                motion_rects = candidate_rects if gated_motion_detected else []

                for (x, y, w, h) in motion_rects:
                    cv2.rectangle(annotated, (x, y), (x + w, y + h), (0, 255, 0), 2)
                    cv2.putText(
                        annotated,
                        "Motion Detected",
                        (x, y - 10),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.5,
                        (0, 255, 0),
                        2,
                    )

                # Recordings get the clean camera frame; overlays are display-only.
                recording_status, _ = self.check_recording_status(
                    gated_motion_detected, raw_frame
                )

                # Add recording indicator to the frame if recording
                if self.recording:
                    elapsed_time = time.time() - self.recording_start_time
                    remaining_time = max(0, RECORDING_DURATION - elapsed_time)

                    # Add recording indicator with time remaining
                    cv2.putText(
                        annotated,
                        f"REC {remaining_time:.1f}s",
                        (10, 30),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.7,
                        (0, 0, 255),
                        2,
                    )

                    # Add red circle as recording indicator
                    cv2.circle(annotated, (30, 50), 8, (0, 0, 255), -1)

                return annotated, raw_frame, motion_rects, gated_motion_detected, recording_status
        except Exception as e:
            with self._lock:
                print(f"Error in motion detection: {e}")
                self.last_error_message = str(e)
                self.consecutive_read_failures += 1
                app_logger.log(
                    "error",
                    "camera_read_error",
                    camera_id=str(self.camera_index),
                    camera_source=str(self.camera_index),
                    component="motion_detector",
                    action="detect_motion",
                    error_message=str(e),
                    retry_outcome=(
                        "camera_stopped"
                        if self.consecutive_read_failures >= self.max_consecutive_read_failures
                        else "will_retry"
                    ),
                    consecutive_failures=self.consecutive_read_failures,
                    max_failures=self.max_consecutive_read_failures,
                )
                if self.consecutive_read_failures >= self.max_consecutive_read_failures:
                    self.stop_camera()
                return None, None, [], False, None

    def capture_image(self, orientation: str = "horizontal") -> Optional[Tuple[np.ndarray, str]]:
        """
        Capture a still image from the camera.
        
        Args:
            orientation: Camera orientation ('horizontal' or 'vertical')
            
        Returns:
            Tuple containing the captured frame and filename, or None if capture failed
        """
        with self._lock:
            if not self.feed_active or not self.cap or not self.cap.isOpened():
                return None
            cap = self.cap

        try:
            ret, frame = cap.read()
            if not ret:
                raise RuntimeError("Failed to capture image")

            if orientation == "vertical":
                frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)

            timestamp = time.strftime("%Y%m%d_%H%M%S")
            filename = f"{CAPTURE_DIR}/capture_{timestamp}.png"

            return frame, filename
        except Exception as e:
            print(f"Error capturing image: {e}")
            return None

    def cleanup(self) -> None:
        """Clean up camera resources."""
        if self.recording:
            self.stop_recording()
        self.stop_camera()

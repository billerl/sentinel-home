"""
3D printer: a Bambu Lab printer on the home network (the 3D printer page, its alerts and "how's the print going?").

Everything stays local. Status comes over the printer's own MQTT broker (TLS on port 8883, user "bblp", password =
the access code on its screen), pictures from its chamber camera (RTSPS on port 322, which the printer only opens
with "LAN Only Liveview" switched on). Bambu's cloud and phone app keep working alongside: LAN Only mode stays off.
The access code lives in recorded_videos/bambu.json (mode 600, git-ignored), never in settings or the logs.

The printer sends its whole state once (we ask with "pushall") and after that only what changed, so the state here
is merged message by message. Each print gets an entry in the print diary: a photo of the finished part and a
timelapse put together from one camera picture per layer (or every few layers on tall prints).
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from sentinel.logging_utils import app_logger

CONFIG_NAME = "bambu.json"
FOLDER_NAME = "printer3d"
MQTT_PORT, CAMERA_PORT = 8883, 322
KEEPALIVE = 30.0          # seconds between pings to the printer's broker
SILENT_AFTER = 95.0       # nothing heard for this long = the connection is dead, reconnect
PUSHALL_EVERY = 300.0     # ask for the whole state now and then, in case a change was missed
CAMERA_LINGER = 25.0      # keep the camera open this long after the last picture asked for (the page polls it)
CAMERA_JPEG_EVERY = 0.33  # how often a fresh JPEG is made while someone watches
TIMELAPSE_FRAMES = 420    # about this many pictures per print, at most (one per layer, or every few layers)
MISSED_FRAMES_WARN = 3    # timelapse pictures in a row the camera didn't give before saying so (once per print)
HISTORY_KEEP = 200
CANCELLED = 0x0300400C    # print_error when someone stopped the print

STATE_WORDS = {"IDLE": "Idle", "INIT": "Starting up", "PREPARE": "Getting ready", "SLICING": "Getting ready",
               "RUNNING": "Printing", "PAUSE": "Paused", "FINISH": "Finished", "FAILED": "Stopped"}

# What the printer is busy with (stg_cur), in plain words. -1/255 = nothing special.
STAGES = {
    0: "Printing", 1: "Levelling the bed", 2: "Heating the bed", 3: "Sweeping the XY mechanism", 4: "Changing filament",
    5: "Paused", 6: "Out of filament", 7: "Heating the nozzle", 8: "Calibrating extrusion", 9: "Scanning the bed",
    10: "Checking the first layer", 11: "Identifying the build plate", 12: "Calibrating the lidar",
    13: "Homing the toolhead", 14: "Cleaning the nozzle", 15: "Checking the nozzle temperature",
    16: "Paused by someone", 17: "Paused: the front cover came off", 18: "Calibrating the lidar",
    19: "Calibrating the flow", 20: "Paused: nozzle temperature problem", 21: "Paused: bed temperature problem",
    22: "Unloading filament", 23: "Paused: skipped steps", 24: "Loading filament", 25: "Calibrating motor noise",
    26: "Paused: the AMS lost contact", 27: "Paused: a fan is too slow", 28: "Paused: chamber temperature problem",
    29: "Cooling the chamber", 30: "Paused by the print file", 31: "Motor noise test", 32: "Paused: filament on the nozzle",
    33: "Paused: filament cutter problem", 34: "Paused: first layer problem", 35: "Paused: the nozzle may be clogged",
}
USER_PAUSE = 16
SPEEDS = {1: "Silent", 2: "Standard", 3: "Sport", 4: "Ludicrous"}


# ---------------------------------------------------------------- MQTT 3.1.1, just what the printer needs
def _varint(n: int) -> bytes:
    out = b""
    while True:
        digit, n = n & 0x7F, n >> 7
        out += bytes([digit | (0x80 if n else 0)])
        if not n:
            return out


def _utf8(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def _packet(kind: int, body: bytes) -> bytes:
    return bytes([kind]) + _varint(len(body)) + body


def connect_packet(client_id: str, user: str, password: str, keepalive: int = 60) -> bytes:
    return _packet(0x10, _utf8("MQTT") + bytes([4, 0xC2]) + struct.pack(">H", keepalive)
                   + _utf8(client_id) + _utf8(user) + _utf8(password))


def subscribe_packet(packet_id: int, topic: str) -> bytes:
    return _packet(0x82, struct.pack(">H", packet_id) + _utf8(topic) + b"\x00")


def publish_packet(topic: str, payload: bytes) -> bytes:
    return _packet(0x30, _utf8(topic) + payload)


def parse_publish(header: int, body: bytes) -> Tuple[str, bytes]:
    """(topic, payload) of a PUBLISH packet's body."""
    n = struct.unpack(">H", body[:2])[0]
    topic = body[2:2 + n].decode("utf-8", "replace")
    rest = body[2 + n:]
    if (header >> 1) & 3:  # QoS 1/2 carry a packet id first
        rest = rest[2:]
    return topic, rest


def merge(into: Dict[str, Any], changes: Dict[str, Any]) -> None:
    """The printer's partial updates into the whole state (dicts merged, everything else replaced)."""
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(into.get(key), dict):
            merge(into[key], value)
        else:
            into[key] = value


def serial_from_cert(der: bytes) -> str:
    """The printer's serial number: its TLS certificate's subject common name (the last CN in the certificate;
    the first is the issuer's)."""
    at = der.rfind(b"\x06\x03\x55\x04\x03")
    if at < 0 or at + 7 > len(der):
        return ""
    length = der[at + 6]
    value = der[at + 7:at + 7 + length].decode("ascii", "ignore")
    return value if re.fullmatch(r"[0-9A-Z]{8,20}", value) else ""


def _tls() -> ssl.SSLContext:
    # The printer's certificate is signed by Bambu's own device CA, not a public one: we check the access code, not it.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _packed(value: Any) -> Tuple[float, float]:
    """Newer printers pack a heater's reading as target << 16 | current (whole degrees)."""
    n = int(_num(value))
    return float(n & 0xFFFF), float(n >> 16)


def minutes_words(minutes: float) -> str:
    m = max(0, int(round(minutes)))
    if m < 60:
        return f"{m} minute{'s' if m != 1 else ''}"
    h, m = divmod(m, 60)
    return f"{h} hour{'s' if h != 1 else ''}" + (f" {m} minute{'s' if m != 1 else ''}" if m else "")


def _clock(ts: float) -> str:
    return time.strftime("%I:%M %p", time.localtime(ts)).lstrip("0").replace("AM", "am").replace("PM", "pm")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "print"


def job_name(raw: Any) -> str:
    name = str(raw or "").strip()
    name = re.sub(r"\.(gcode|3mf)$", "", name, flags=re.I)
    name = re.sub(r"\.gcode$", "", name, flags=re.I).strip()
    return name or "the print"


def error_code(value: Any) -> str:
    n = int(_num(value))
    return f"{n >> 16:04X}-{n & 0xFFFF:04X}" if n else ""


def hms_codes(items: Any) -> List[str]:
    out = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            attr, code = int(_num(item.get("attr"))), int(_num(item.get("code")))
            out.append(f"{attr >> 16:04X}-{attr & 0xFFFF:04X}-{code >> 16:04X}-{code & 0xFFFF:04X}")
    return out


# ---------------------------------------------------------------- the chamber camera
class PrinterCamera:
    """The printer's camera, open only while someone looks or a print is running (one stream; the printer allows
    very few). Keeps the newest picture as a JPEG for the page and the newest full frame for alerts."""

    def __init__(self, url: Callable[[], Optional[str]], busy: Callable[[], bool],
                 opener: Optional[Callable[[str], Any]] = None) -> None:
        self._url, self._busy = url, busy
        self._opener = opener or _open_stream
        self._lock = threading.Lock()
        self._frame = None
        self._frame_at = 0.0
        self._jpeg: Optional[bytes] = None
        self._jpeg_at = 0.0
        self._wanted_until = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.error = ""
        self.open = False

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="printer-camera", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:  # (let it release the stream: killing FFmpeg mid-read crashes the process)
            self._thread.join(timeout=12.0)

    def want(self) -> None:
        self._wanted_until = time.time() + CAMERA_LINGER

    def _needed(self) -> bool:
        return time.time() < self._wanted_until or self._busy()

    def jpeg(self) -> Tuple[Optional[bytes], float]:
        """The newest picture for the page (and keep the camera open a little longer)."""
        self.want()
        with self._lock:
            return self._jpeg, self._jpeg_at

    def snapshot(self, wait: float = 12.0, newer_than: float = 0.0) -> Optional[bytes]:
        """A full-size picture for an alert or the diary, opening the camera if needed (None if it won't open)."""
        import cv2

        self.want()
        end = time.time() + wait
        while True:
            with self._lock:
                frame, at = self._frame, self._frame_at
            if frame is not None and at > newer_than and time.time() - at < 5:
                ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
                return buf.tobytes() if ok else None
            if time.time() > end or self._stop.is_set():
                return None
            time.sleep(0.25)

    def _run(self) -> None:
        import cv2

        backoff = 5.0
        while not self._stop.is_set():
            url = self._url()
            if not url or not self._needed():
                self._stop.wait(1.0)
                continue
            cap = self._opener(url)
            if cap is None or not cap.isOpened():
                self.error = "The printer's camera didn't answer. Is LAN Only Liveview on (printer: Settings > LAN Only)?"
                app_logger.log("warning", "printer3d_camera_failed", component="printer3d", action="camera")
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 120.0)
                continue
            self.open, self.error, backoff = True, "", 5.0
            app_logger.log("info", "printer3d_camera_open", component="printer3d", action="camera")
            misses = 0
            try:
                while not self._stop.is_set() and self._needed():
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        misses += 1
                        if misses > 20:
                            break
                        time.sleep(0.1)
                        continue
                    misses = 0
                    now = time.time()
                    with self._lock:
                        self._frame, self._frame_at = frame, now
                        stale = now - self._jpeg_at >= CAMERA_JPEG_EVERY
                    if stale and now < self._wanted_until:
                        small = cv2.resize(frame, (1280, 720), interpolation=cv2.INTER_AREA) \
                            if frame.shape[1] > 1280 else frame
                        ok, buf = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
                        if ok:
                            with self._lock:
                                self._jpeg, self._jpeg_at = buf.tobytes(), now
            finally:
                cap.release()
                self.open = False
                app_logger.log("info", "printer3d_camera_closed", component="printer3d", action="camera")


def _open_stream(url: str):
    import cv2

    return cv2.VideoCapture(url, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000,
                                                  cv2.CAP_PROP_READ_TIMEOUT_MSEC, 10000])


# ---------------------------------------------------------------- the printer
class Printer3D:
    """One Bambu printer: connection, state, commands, the print diary and the alerts."""

    def __init__(self, folder: str, notify: Optional[Callable[[str, Optional[bytes], Optional[str]], None]] = None,
                 speak: Optional[Callable[[str], None]] = None, connect: bool = True) -> None:
        self.folder = os.path.join(folder, FOLDER_NAME)
        self.config_path = os.path.join(folder, CONFIG_NAME)
        self.notify = notify        # (text, jpeg or None, video path or None): Telegram + the "Hear alerts" pages
        self.speak = speak          # Jarvis, out loud (daytime only)
        self._connect_enabled = connect
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._state: Dict[str, Any] = {}
        self._replies: Dict[str, Dict[str, Any]] = {}
        self._sock: Optional[ssl.SSLSocket] = None
        self._seq = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.online = False
        self.last_heard = 0.0
        self.connect_error = ""
        self.config = self._load_config()
        self.journal = self._load_journal()
        self._last_layer = -1
        self._stopped_here = False  # (the page's Stop: "was stopped", not "failed")
        self._paused_here = 0.0     # (the page's Pause: no alert for it)
        self.camera = PrinterCamera(self.camera_url, self._printing)

    # ---- setup
    def _load_config(self) -> Dict[str, str]:
        try:
            with open(self.config_path, encoding="utf-8") as f:
                data = json.load(f)
            return {k: str(data.get(k) or "") for k in ("host", "code", "serial", "name")}
        except (OSError, ValueError, AttributeError):
            return {"host": "", "code": "", "serial": "", "name": ""}

    def configured(self) -> bool:
        return bool(self.config.get("host") and self.config.get("code"))

    def save_config(self, host: str, code: str, name: str = "") -> Tuple[bool, str]:
        host, code = str(host or "").strip(), str(code or "").strip()
        if not re.fullmatch(r"[0-9A-Za-z.\-]{3,64}", host):
            return False, "That printer address doesn't look right (it's on the printer's screen, like 192.168.1.50)."
        if not code and self.config.get("host") == host:
            code = self.config.get("code", "")  # (keeping the saved code: the page never shows it)
        if not re.fullmatch(r"[0-9A-Za-z]{6,16}", code):
            return False, "The access code is the 8 letters and numbers on the printer's LAN Only screen."
        serial = self._probe(host, code)
        if serial is None:
            return False, ("The printer didn't accept that. Check the address and the access code "
                           "(printer: Settings > LAN Only).")
        self.config = {"host": host, "code": code, "serial": serial,
                       "name": str(name or "").strip()[:40] or self.config.get("name") or ""}
        tmp = self.config_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.config, f)
        os.replace(tmp, self.config_path)
        app_logger.log("info", "printer3d_setup", component="printer3d", action="setup")
        self._reconnect()
        return True, "Connected to the printer."

    def _probe(self, host: str, code: str) -> Optional[str]:
        """The printer's serial if it accepts this access code (None if not)."""
        try:
            sock = _tls().wrap_socket(socket.create_connection((host, MQTT_PORT), 8))
        except OSError:
            return None
        try:
            sock.settimeout(8)
            serial = serial_from_cert(sock.getpeercert(binary_form=True) or b"")
            sock.sendall(connect_packet(f"sentinel-{os.getpid()}-probe", "bblp", code))
            header, body = _read_packet(sock)
            return serial if header >> 4 == 2 and len(body) >= 2 and body[1] == 0 and serial else None
        except (OSError, ValueError, EOFError):
            return None
        finally:
            sock.close()

    def camera_url(self) -> Optional[str]:
        if not self.configured():
            return None
        return f"rtsps://bblp:{self.config['code']}@{self.config['host']}:{CAMERA_PORT}/streaming/live/1"

    @property
    def name(self) -> str:
        return self.config.get("name") or self._model() or "3D printer"

    def _model(self) -> str:
        serial = self.config.get("serial", "")
        return {"20P": "X2D", "094": "H2D", "00M": "X1C", "03W": "X1E", "01P": "P1S", "01S": "P1P",
                "039": "A1", "030": "A1 mini", "22E": "P2S"}.get(serial[:3], "")

    # ---- connection
    def start(self) -> None:
        if self._thread is None and self._connect_enabled:
            self._thread = threading.Thread(target=self._run, name="printer3d", daemon=True)
            self._thread.start()
            self.camera.start()

    def stop(self) -> None:
        self._stop.set()
        self.camera.stop()
        self._close()

    def _close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self.online = False

    def _reconnect(self) -> None:
        self._close()  # (the loop notices and connects again with the new settings)
        self.start()

    def _run(self) -> None:
        backoff = 5.0
        while not self._stop.is_set():
            if not self.configured():
                self._stop.wait(5.0)
                continue
            try:
                self._session()
                backoff = 5.0
            except (OSError, ValueError, EOFError, ssl.SSLError) as e:
                if self.online or not self.connect_error:
                    app_logger.log("warning", "printer3d_disconnected", error=str(e)[:200], component="printer3d",
                                   action="connect")
                self.connect_error = "The printer isn't answering on the network."
            self._close()
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 120.0)

    def _session(self) -> None:
        cfg = dict(self.config)
        sock = _tls().wrap_socket(socket.create_connection((cfg["host"], MQTT_PORT), 10))
        sock.settimeout(5.0)
        self._sock = sock
        sock.sendall(connect_packet(f"sentinel-{os.getpid()}", "bblp", cfg["code"], int(KEEPALIVE * 2)))
        header, body = _read_packet(sock)
        if header >> 4 != 2 or len(body) < 2 or body[1] != 0:
            self.connect_error = "The printer refused the access code (it changes if ↻ is pressed on its screen)."
            raise ValueError("connection refused")
        sock.sendall(subscribe_packet(1, f"device/{cfg['serial']}/report"))
        self.online, self.connect_error = True, ""
        self.last_heard = time.time()
        app_logger.log("info", "printer3d_connected", component="printer3d", action="connect")
        self._pushall()
        pinged = pushed = time.time()
        while not self._stop.is_set() and self._sock is sock:
            try:
                header, body = _read_packet(sock)
            except socket.timeout:
                header = None
            now = time.time()
            if header is not None:
                self.last_heard = now
                if header >> 4 == 3:
                    self._on_message(*parse_publish(header, body))
            if now - pinged >= KEEPALIVE:
                self._send(b"\xc0\x00")
                pinged = now
            if now - pushed >= PUSHALL_EVERY:
                self._pushall()
                pushed = now
            if now - self.last_heard > SILENT_AFTER:
                raise OSError("the printer went quiet")

    def _send(self, raw: bytes) -> bool:
        sock = self._sock
        if sock is None:
            return False
        with self._send_lock:
            try:
                sock.sendall(raw)
                return True
            except OSError:
                return False

    def _request(self, payload: Dict[str, Any]) -> bool:
        return self._send(publish_packet(f"device/{self.config['serial']}/request", json.dumps(payload).encode()))

    def _next_seq(self) -> str:
        self._seq += 1
        return str(20000 + self._seq % 10000)

    def _pushall(self) -> None:
        self._request({"pushing": {"sequence_id": self._next_seq(), "command": "pushall", "version": 1,
                                   "push_target": 1}})

    # ---- messages
    def _on_message(self, _topic: str, payload: bytes) -> None:
        try:
            msg = json.loads(payload)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        for part in ("print", "system"):
            body = msg.get(part)
            if isinstance(body, dict) and body.get("command") not in (None, "push_status") \
                    and body.get("sequence_id") is not None:
                with self._lock:
                    self._replies[str(body["sequence_id"])] = body
        body = msg.get("print")
        if isinstance(body, dict) and body.get("command") == "push_status":
            with self._lock:
                before = dict(self._state)
                merge(self._state, body)
                state = dict(self._state)
            try:
                self._watch(before, state)
            except Exception as e:  # (never lose the connection over an alert)
                app_logger.log("error", "printer3d_watch_failed", error=str(e)[:300], component="printer3d",
                               action="watch")

    def state(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._state))

    def _printing(self) -> bool:
        with self._lock:
            return self._state.get("gcode_state") in ("RUNNING", "PREPARE", "PAUSE")

    # ---- commands from the page
    @property
    def can_start(self) -> bool:
        """False once the printer has refused a start (newer firmware takes it only from Bambu's own apps)."""
        return not self.journal.get("start_locked")

    def command(self, action: str, value: Any = None) -> Tuple[bool, str]:
        if action == "allow_start":  # ("I've turned Developer Mode on": try starting prints from here again)
            self.journal["start_locked"] = False
            self._save_journal()
            return True, "OK: Sentinel will offer Start again."
        if not self.online:
            return False, "The printer isn't connected right now."
        seq = self._next_seq()
        if action in ("light_on", "light_off"):
            mode = "on" if action == "light_on" else "off"
            payload = {"system": {"sequence_id": seq, "command": "ledctrl", "led_node": "chamber_light",
                                  "led_mode": mode, "led_on_time": 500, "led_off_time": 500, "loop_times": 0,
                                  "interval_time": 0}}
            done = "Light on." if mode == "on" else "Light off."
        elif action in ("pause", "resume", "stop"):
            if not self._printing():
                return False, "Nothing is printing."
            payload = {"print": {"sequence_id": seq, "command": action, "param": ""}}
            done = {"pause": "Paused.", "resume": "Carrying on.", "stop": "Stopped the print."}[action]
            if action == "stop":
                self._stopped_here = True
        elif action == "speed":
            level = int(_num(value))
            if level not in SPEEDS:
                return False, "Pick a speed."
            payload = {"print": {"sequence_id": seq, "command": "print_speed", "param": str(level)}}
            done = f"Speed: {SPEEDS[level]}."
        else:
            return False, "I don't know that one."
        if not self._request(payload):
            return False, "The printer isn't connected right now."
        app_logger.log("info", "printer3d_command", what=action, component="printer3d", action="command")
        refused = self._refusal(self._wait_reply(seq, 6.0), action)
        if refused:
            return False, refused
        if action == "pause":
            self._paused_here = time.time()
        self._pushall()
        return True, done

    def _wait_reply(self, seq: str, seconds: float) -> Optional[Dict[str, Any]]:
        end = time.time() + seconds
        while time.time() < end:
            with self._lock:
                reply = self._replies.pop(seq, None)
            if reply is not None:
                return reply
            time.sleep(0.2)
        return None

    @staticmethod
    def _refusal(reply: Optional[Dict[str, Any]], action: str) -> str:
        """The printer's "no" in words ("" = it didn't say no)."""
        if reply is None or str(reply.get("result", "success")).lower() in ("success", "ok", ""):
            return ""
        reason = str(reply.get("reason") or reply.get("err_code") or "")[:120]
        app_logger.log("warning", "printer3d_command_refused", what=action, reason=reason, component="printer3d",
                       action="command")
        return ("The printer said no" + (f" ({reason})" if reason else "") +
                ". Its newer firmware may only take this from Bambu's own apps unless Developer Mode is on.")

    def start_print(self, remote: str, slot: str, md5: str, name: str) -> Tuple[bool, str]:
        """Start a print file already on the printer's storage, fed from this AMS slot ("0-1" = AMS 1, slot 2).
        The caller has had someone look at the plate first."""
        if not self.online:
            return False, "The printer isn't connected right now."
        if self._printing():
            return False, "It's busy with another print."
        seq = self._next_seq()
        m = re.fullmatch(r"(\d+)-(\d+)", slot or "")
        ams, tray = (int(m.group(1)), int(m.group(2))) if m else (None, None)
        payload = {"print": {
            "sequence_id": seq, "command": "project_file", "param": "Metadata/plate_1.gcode",
            "project_id": "0", "profile_id": "0", "task_id": "0", "subtask_id": "0", "subtask_name": name,
            "file": remote, "url": f"ftp:///{remote}", "md5": md5,
            "timelapse": False, "bed_type": "auto", "bed_levelling": True, "flow_cali": True,
            "vibration_cali": False, "layer_inspect": True,
            "use_ams": ams is not None,
            "ams_mapping": [ams * 4 + tray] if ams is not None else [-1],
            "ams_mapping2": [{"ams_id": ams, "slot_id": tray}] if ams is not None else [{"ams_id": 255, "slot_id": 0}],
        }}
        if not self._request(payload):
            return False, "The printer isn't connected right now."
        app_logger.log("info", "printer3d_start_sent", component="printer3d", action="start")
        reply = self._wait_reply(seq, 8.0)
        if self._refusal(reply, "start"):
            self.journal["start_locked"] = True  # (remembered: from now on the file goes on, the printer's screen starts it)
            self._save_journal()
            return False, ("The printer only takes a start from Bambu's own apps. It's on its USB stick: start it "
                           "on the printer's screen (Files).")
        end = time.time() + 25.0
        while time.time() < end:  # (the reply alone isn't proof: wait for it to start getting ready)
            if self._printing():
                return True, f"Started {name}. I'll send a picture once the first layer is down."
            time.sleep(0.5)
        app_logger.log("warning", "printer3d_start_unclear", component="printer3d", action="start")
        return False, "The printer didn't start it. Its screen may say why (or start it from Files there)."

    # ---- what the page shows
    def view(self) -> Dict[str, Any]:
        s = self.state()
        gstate = str(s.get("gcode_state") or "")
        stage = int(_num(s.get("stg_cur"), -1))
        layers, layer = int(_num(s.get("total_layer_num"))), int(_num(s.get("layer_num")))
        left = _num(s.get("mc_remaining_time"))
        running = gstate in ("RUNNING", "PREPARE", "PAUSE")
        cur = self.journal.get("current") or {}
        out: Dict[str, Any] = {
            "configured": self.configured(), "online": self.online, "name": self.name,
            "error": self.connect_error if not self.online else "",
            "host": self.config.get("host", ""), "has_state": bool(s),
            "state": gstate, "words": STATE_WORDS.get(gstate, gstate.title() if gstate else "…"),
            "stage": STAGES.get(stage, "") if running and stage not in (-1, 255, 0) else "",
            "printing": running,
            "job": {
                "name": job_name(s.get("subtask_name")), "percent": int(_num(s.get("mc_percent"))),
                "layer": layer, "layers": layers, "left_min": int(left),
                "eta": time.time() + left * 60 if running and left > 0 else None,
                "started": cur.get("started") if running else None,
            } if gstate else None,
            "temps": self._temps(s),
            "filament": self._filament(s),
            "light": next((x.get("mode") == "on" for x in s.get("lights_report") or []
                           if isinstance(x, dict) and x.get("node") == "chamber_light"), None),
            "speed": int(_num(s.get("spd_lvl"))) or None,
            "speeds": SPEEDS,
            "problem": self._problem(s),
            "wifi": s.get("wifi_signal") or "",
            "camera": {"open": self.camera.open, "error": self.camera.error},
            "can_start": self.can_start,
            "history": [dict(p) for p in self.journal.get("prints", [])[:40]],
            "now": time.time(),
        }
        return out

    @staticmethod
    def _temps(s: Dict[str, Any]) -> List[Dict[str, Any]]:
        temps: List[Dict[str, Any]] = []
        dev = s.get("device") if isinstance(s.get("device"), dict) else {}
        ext = ((dev.get("extruder") or {}).get("info")) if isinstance(dev.get("extruder"), dict) else None
        if isinstance(ext, list) and len(ext) > 1:
            names = {0: "Right nozzle", 1: "Left nozzle"}
            for e in ext:
                if isinstance(e, dict):
                    now, target = _packed(e.get("temp"))
                    temps.append({"name": names.get(int(_num(e.get("id"))), "Nozzle"), "now": now, "target": target,
                                  "max": 320})
        else:
            temps.append({"name": "Nozzle", "now": _num(s.get("nozzle_temper")),
                          "target": _num(s.get("nozzle_target_temper")), "max": 320})
        temps.append({"name": "Bed", "now": _num(s.get("bed_temper")), "target": _num(s.get("bed_target_temper")),
                      "max": 120})
        chamber = None
        if isinstance(dev.get("ctc"), dict):
            chamber = _packed((dev["ctc"].get("info") or {}).get("temp"))
        elif s.get("chamber_temper") is not None:
            chamber = (_num(s.get("chamber_temper")), 0.0)
        if chamber is not None:
            temps.append({"name": "Chamber", "now": chamber[0], "target": chamber[1], "max": 70})
        return temps

    @staticmethod
    def _filament(s: Dict[str, Any]) -> Dict[str, Any]:
        ams = s.get("ams") if isinstance(s.get("ams"), dict) else {}
        active = set()
        dev = s.get("device") if isinstance(s.get("device"), dict) else {}
        ext = ((dev.get("extruder") or {}).get("info")) if isinstance(dev.get("extruder"), dict) else None
        for e in ext if isinstance(ext, list) else []:
            snow = int(_num((e or {}).get("snow"), 65535))
            if snow not in (65535, 65279) and (e or {}).get("stat"):
                active.add((snow >> 8, snow & 0xFF))
        tray_now = int(_num(ams.get("tray_now"), 255))
        if tray_now < 254:
            active.add((tray_now // 4, tray_now % 4))
        units = []
        for unit in ams.get("ams") or []:
            if not isinstance(unit, dict):
                continue
            uid = int(_num(unit.get("id")))
            slots = []
            for tray in unit.get("tray") or []:
                if not isinstance(tray, dict):
                    continue
                tid = int(_num(tray.get("id")))
                kind = str(tray.get("tray_type") or "")
                color = str(tray.get("tray_color") or "")[:6]
                slots.append({"slot": tid + 1, "empty": not kind, "type": kind,
                              "brand": str(tray.get("tray_sub_brands") or kind),
                              "color": "#" + color if re.fullmatch(r"[0-9A-Fa-f]{6}", color) else "",
                              "remain": int(_num(tray.get("remain"), -1)), "active": (uid, tid) in active})
            humidity = unit.get("humidity_raw")
            units.append({"id": uid, "name": f"AMS {uid + 1}" if len(ams.get("ams") or []) > 1 else "AMS",
                          "slots": slots, "humidity": int(_num(humidity)) if humidity not in (None, "") else None,
                          "temp": _num(unit.get("temp")) if unit.get("temp") not in (None, "") else None})
        external = []
        for tray in s.get("vir_slot") or ([s["vt_tray"]] if isinstance(s.get("vt_tray"), dict) else []):
            if isinstance(tray, dict) and tray.get("tray_type"):
                color = str(tray.get("tray_color") or "")[:6]
                external.append({"type": str(tray["tray_type"]), "brand": str(tray.get("tray_sub_brands") or ""),
                                 "color": "#" + color if re.fullmatch(r"[0-9A-Fa-f]{6}", color) else ""})
        return {"units": units, "external": external}

    @staticmethod
    def _problem(s: Dict[str, Any]) -> str:
        err = int(_num(s.get("print_error")))
        codes = hms_codes(s.get("hms"))
        if err and err != CANCELLED:
            return f"The printer reports a problem (code {error_code(err)}): its screen says more."
        if codes:
            return f"The printer shows a message on its screen (code {codes[0]})."
        return ""

    # ---- the print diary and alerts
    def _journal_path(self) -> str:
        return os.path.join(self.folder, "journal.json")

    def _load_journal(self) -> Dict[str, Any]:
        try:
            with open(self._journal_path(), encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("prints"), list):
                return data
        except (OSError, ValueError):
            pass
        return {"current": None, "prints": []}

    def _save_journal(self) -> None:
        os.makedirs(self.folder, exist_ok=True)
        tmp = self._journal_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.journal, f)
        os.replace(tmp, self._journal_path())

    @staticmethod
    def _job_key(s: Dict[str, Any]) -> str:
        return str(s.get("subtask_id") or s.get("task_id") or s.get("job_id") or "") + "|" + str(s.get("subtask_name") or "")

    def _watch(self, before: Dict[str, Any], s: Dict[str, Any]) -> None:
        """Turn state changes into the diary and the alerts."""
        gstate, was = s.get("gcode_state"), before.get("gcode_state")
        key = self._job_key(s)
        cur = self.journal.get("current")
        if gstate in ("PREPARE", "RUNNING", "PAUSE") and (cur is None or cur.get("key") != key):
            self._begin(s, key, announce=bool(before))
            cur = self.journal.get("current")
        if cur is None or cur.get("key") != key:
            return
        layer = int(_num(s.get("layer_num")))
        if gstate == "RUNNING" and layer != self._last_layer:
            self._last_layer = layer
            total = int(_num(s.get("total_layer_num")))
            if total > 0 and total != cur.get("layers"):  # (at the start it can still be the last job's count)
                cur["layers"] = total
            if layer >= 1:
                self._timelapse_frame(cur, layer)
            if layer >= 2 and not cur.get("first_layer_sent"):
                cur["first_layer_sent"] = True
                self._save_journal()
                self._later(self._first_layer, cur, s)
        if gstate == "PAUSE" and was != "PAUSE" and was is not None:
            stage = int(_num(s.get("stg_cur"), -1))
            paused_here = time.time() - self._paused_here < 30
            if stage != USER_PAUSE and not paused_here:
                self._later(self._paused, cur, s)
        if gstate in ("FINISH", "FAILED") and was != gstate:
            self.journal["current"] = None
            self._save_journal()
            self._later(self._ended, cur, s)

    def _begin(self, s: Dict[str, Any], key: str, announce: bool) -> None:
        started = time.time()
        name = job_name(s.get("subtask_name"))
        cur = {"key": key, "id": time.strftime("%Y%m%d-%H%M%S", time.localtime(started)) + "-" + _slug(name),
               "name": name, "started": started, "layers": int(_num(s.get("total_layer_num"))),
               "first_layer_sent": False}
        self.journal["current"] = cur
        self._last_layer = -1
        self._stopped_here = False
        self._save_journal()
        app_logger.log("info", "printer3d_print_started", component="printer3d", action="watch")
        if announce and self.notify:
            left = _num(s.get("mc_remaining_time"))
            when = f" It should take about {minutes_words(left)} (done around {_clock(started + left * 60)})." \
                if left > 0 else ""
            self.notify(f"🧊 The {self.name} started printing {name}.{when}", None, None)

    def _frames_dir(self, cur: Dict[str, Any]) -> str:
        return os.path.join(self.folder, "prints", cur["id"], "frames")

    def _timelapse_frame(self, cur: Dict[str, Any], layer: int) -> None:
        layers = max(1, int(cur.get("layers") or 0) or 1)
        stride = max(1, math.ceil(layers / TIMELAPSE_FRAMES))
        if layer % stride:
            return
        self._later(self._grab_frame, cur)

    def _grab_frame(self, cur: Dict[str, Any]) -> None:
        jpeg = self.camera.snapshot(wait=8.0)
        if not jpeg:
            self._no_picture(cur)
            return
        cur["missed"] = 0
        folder = self._frames_dir(cur)
        os.makedirs(folder, exist_ok=True)
        n = len([f for f in os.listdir(folder) if f.endswith(".jpg")]) + 1  # (counts on after a restart)
        cur["frames"] = n
        with open(os.path.join(folder, f"{n:05d}.jpg"), "wb") as f:
            f.write(jpeg)

    def _no_picture(self, cur: Dict[str, Any]) -> None:
        """Say once per print when the timelapse is getting no pictures (2026-12-22: Bambu Studio's camera view was
        left open all night; the printer streams to one viewer at a time, so the timelapse and photo were empty)."""
        cur["missed"] = cur.get("missed", 0) + 1
        if cur["missed"] < MISSED_FRAMES_WARN or cur.get("camera_warned"):
            return
        cur["camera_warned"] = True
        self._save_journal()
        app_logger.log("warning", "printer3d_timelapse_no_pictures", camera_open=bool(self.camera.open),
                       component="printer3d", action="timelapse")
        if self.camera.open:
            text = (f"📷 I can't get pictures from the {self.name}'s camera, so {cur['name']} has no timelapse. Something "
                    "else is probably watching it (Bambu Studio's Device tab or the Bambu Handy app): the printer only "
                    "streams to one viewer at a time. Close that and the timelapse carries on.")
        else:
            text = (f"📷 The {self.name}'s camera isn't answering, so {cur['name']} has no timelapse. "
                    + (self.camera.error or ""))
        if self.notify:
            self.notify(text.strip(), None, None)

    def _later(self, fn: Callable[..., None], *args: Any) -> None:
        def run() -> None:
            try:
                fn(*args)
            except Exception as e:
                app_logger.log("error", "printer3d_task_failed", task=fn.__name__, error=str(e)[:300],
                               component="printer3d", action="watch")
        threading.Thread(target=run, name="printer3d-" + fn.__name__, daemon=True).start()

    def _first_layer(self, cur: Dict[str, Any], s: Dict[str, Any]) -> None:
        jpeg = self.camera.snapshot()
        if self.notify:
            self.notify(f"🧊 First layer of {cur['name']} is down. Here's how it looks.", jpeg, None)

    def _paused(self, cur: Dict[str, Any], s: Dict[str, Any]) -> None:
        stage = int(_num(s.get("stg_cur"), -1))
        why = STAGES.get(stage, "")
        why = why.replace("Paused: ", "") if why.startswith("Paused") and why != "Paused" else why
        problem = self._problem(s)
        text = f"⏸️ The {self.name} paused {cur['name']}" + (f": {why.lower()}." if why and why != "Paused" else ".")
        if problem:
            text += " " + problem
        jpeg = self.camera.snapshot()
        if self.notify:
            self.notify(text, jpeg, None)
        self._say(text)

    def _ended(self, cur: Dict[str, Any], s: Dict[str, Any]) -> None:
        finished = s.get("gcode_state") == "FINISH"
        err = int(_num(s.get("print_error")))
        cancelled = not finished and (err == CANCELLED or self._stopped_here)
        ended = time.time()
        time.sleep(4.0)  # (the head parks out of the way)
        jpeg = self.camera.snapshot()
        folder = os.path.join(self.folder, "prints", cur["id"])
        os.makedirs(folder, exist_ok=True)
        entry = {"id": cur["id"], "name": cur["name"], "started": cur["started"], "ended": ended,
                 "minutes": round((ended - cur["started"]) / 60), "layers": cur.get("layers") or 0,
                 "result": "finished" if finished else "cancelled" if cancelled else "failed",
                 "percent": int(_num(s.get("mc_percent"))), "cover": "", "video": ""}
        if not finished and not cancelled:
            entry["problem"] = self._problem(s)
        if jpeg:
            with open(os.path.join(folder, "cover.jpg"), "wb") as f:
                f.write(jpeg)
            entry["cover"] = "cover.jpg"
        video = self._make_timelapse(cur, folder, jpeg)
        if video:
            entry["video"] = os.path.basename(video)
        self.journal["prints"] = ([entry] + [p for p in self.journal.get("prints", []) if p.get("id") != entry["id"]]
                                  )[:HISTORY_KEEP]
        self._save_journal()
        app_logger.log("info", "printer3d_print_ended", result=entry["result"], minutes=entry["minutes"],
                       frames=cur.get("frames", 0), component="printer3d", action="watch")
        took = minutes_words(entry["minutes"])
        if finished:
            text = f"✅ The {self.name} finished {cur['name']} ({took})."
        elif cancelled:
            text = f"⏹️ {cur['name']} was stopped after {took} ({entry['percent']}%)."
        else:
            text = f"⚠️ The {self.name} stopped {cur['name']} at {entry['percent']}%. " + (entry.get("problem") or "")
        if self.notify:
            self.notify(text.strip(), jpeg, video if video and not cancelled else None)
        if not cancelled:
            self._say(text)

    def _say(self, text: str) -> None:
        hour = time.localtime().tm_hour
        if self.speak and 7 <= hour < 22:  # (not in the night: the printer can finish at 3 am)
            words = re.sub(r"[^\w\s.,:%'()-]", "", text).strip()
            words = re.sub(r"\(code [^)]*\)", "", words).replace(" its screen says more.", "")
            self.speak(words.replace("X2D", "X 2 D"))

    def _make_timelapse(self, cur: Dict[str, Any], folder: str, last: Optional[bytes]) -> Optional[str]:
        frames_dir = self._frames_dir(cur)
        try:
            frames = sorted(f for f in os.listdir(frames_dir) if f.endswith(".jpg"))
        except OSError:
            return None
        if len(frames) < 12:
            shutil.rmtree(frames_dir, ignore_errors=True)
            return None
        if last:  # hold on the finished part for a moment at the end
            n = len(frames)
            for i in range(1, 25):
                with open(os.path.join(frames_dir, f"{n + i:05d}.jpg"), "wb") as f:
                    f.write(last)
        fps = max(12, min(30, round(len(frames) / 12)))
        out = os.path.join(folder, "timelapse.mp4")
        try:
            import imageio_ffmpeg

            exe = imageio_ffmpeg.get_ffmpeg_exe()
            result = subprocess.run(
                [exe, "-y", "-loglevel", "error", "-framerate", str(fps), "-i", os.path.join(frames_dir, "%05d.jpg"),
                 "-vf", "scale=1280:-2,format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-crf", "27",
                 "-movflags", "+faststart", out],
                capture_output=True, timeout=600, check=False)
            ok = result.returncode == 0 and os.path.exists(out)
            if not ok:
                app_logger.log("warning", "printer3d_timelapse_failed", error=result.stderr.decode()[-300:],
                               component="printer3d", action="timelapse")
        except (ImportError, OSError, subprocess.TimeoutExpired) as e:
            app_logger.log("warning", "printer3d_timelapse_failed", error=str(e)[:300], component="printer3d",
                           action="timelapse")
            ok = False
        shutil.rmtree(frames_dir, ignore_errors=True)
        return out if ok else None

    def print_file(self, print_id: str, name: str) -> Optional[str]:
        """A diary entry's cover picture or timelapse (None if there's no such file)."""
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-z0-9-]{1,40}", print_id or "") or name not in ("cover.jpg",
                                                                                                    "timelapse.mp4"):
            return None
        path = os.path.join(self.folder, "prints", print_id, name)
        return path if os.path.isfile(path) else None

    # ---- "how's the print going?"
    def answer(self) -> str:
        if not self.configured():
            return "There's no 3D printer set up yet (Home > 3D printer)."
        if not self.online:
            return f"I can't reach the {self.name} right now."
        v = self.view()
        job, words = v.get("job") or {}, v["words"]
        if v["printing"]:
            text = f"The {v['name']} is {words.lower()} {job['name']}" if words != "Paused" \
                else f"The {v['name']} has paused {job['name']}"
            text += f": {job['percent']}% done"
            if job.get("layers"):
                text += f", layer {job['layer']} of {job['layers']}"
            if job.get("left_min") and v["state"] != "PAUSE":
                text += f", about {minutes_words(job['left_min'])} left (done around {_clock(job['eta'])})"
            text += "."
            if v["stage"] and v["stage"] not in ("Printing",):
                text += f" Right now: {v['stage'].lower()}."
            if v["problem"]:
                text += " " + v["problem"]
            return text
        last = (v["history"] or [None])[0]
        if v["state"] == "FINISH" and last:
            return f"The {v['name']} finished {last['name']} at {_clock(last['ended'])}. It's not printing now."
        if v["state"] == "FAILED" and last:
            return f"The {v['name']} isn't printing. The last print, {last['name']}, stopped at {last['percent']}%."
        return f"The {v['name']} isn't printing right now."


def _read_packet(sock) -> Tuple[int, bytes]:
    def exactly(n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                raise EOFError("the printer closed the connection")
            data += chunk
        return data

    header = exactly(1)[0]
    size, mult = 0, 1
    for _ in range(4):
        digit = exactly(1)[0]
        size += (digit & 0x7F) * mult
        mult *= 128
        if not digit & 0x80:
            break
    return header, exactly(size) if size else b""


# "how's the print going?", "is the 3D printer done?", "how long left on the print?"
_PRINTER = r"(?:the\s+)?(?:3\s*-?\s*d|three\s*-?\s*d)\s+print(?:er|ing)?|(?:the\s+)?(?:bambu|x\s*2\s*d)(?:\s+printer)?"
_THE_PRINT = rf"(?:{_PRINTER}|(?:the|my|our)\s+print)"  # (never a bare "printer": that's the paper one)
_DONE = r"(?:done|finish(?:ed|es)?|ready|over|complete)\b"
QUESTION = re.compile(
    rf"(?:how(?:'?s| is| are)\s+(?:the\s+|my\s+|our\s+)?(?:3\s*-?\s*d\s+)?prints?(?:ing)?\s+(?:going|coming(?:\s+along)?|doing)"
    rf"|how\s+(?:much\s+)?(?:long|time)\s+(?:is\s+)?(?:left\s+)?(?:on|for)\s+(?:the\s+|my\s+)?(?:3\s*-?\s*d\s+)?print\b"
    rf"|(?:is|has)\s+(?:the\s+|my\s+)?(?:3\s*-?\s*d\s+)?print\s+(?:done|finished|ready)"
    rf"|(?:what(?:'?s| is)|how(?:'?s| is))\s+(?:{_PRINTER})\s*(?:doing|up\s+to)?"
    rf"|(?:is|has)\s+(?:{_PRINTER})\s+(?:done|finished|still\s+printing|printing|busy)"
    rf"|(?:{_PRINTER})\s+status"
    # "what time will the 3D print be done?", "ask Sentinel when the 3D printer will be done" (2026-12-24: went to Claude)
    rf"|(?:when|what\s+time|how\s+(?:long|soon)|how\s+much\s+longer)\b.{{0,20}}?\b{_THE_PRINT}\b.{{0,16}}?\b{_DONE}"
    rf"|how\s+much\s+(?:longer|time)\b.{{0,12}}?\b(?:on|for|does|has)\s+{_THE_PRINT}\b"
    rf"|will\s+{_THE_PRINT}\s+be\s+{_DONE})",
    re.I)

SHOW_WORDS = re.compile(rf"^(?:{_PRINTER}|(?:the\s+)?print(?:er)?\s+cam(?:era)?|(?:the\s+)?3d\s+print(?:er)?\s+cam(?:era)?"
                        rf"|(?:the\s+)?print\b)$", re.I)


def printer_question(text: str) -> bool:
    return bool(QUESTION.search(text.strip().rstrip("?.! ")))

"""
Slicing for the 3D printer: a model sent from a phone or Telegram (STL, 3MF, OBJ, STEP) becomes a print file on the
printer, ready to start from its screen.

Bambu Studio does the slicing (its command line, run on this computer: the Flathub app com.bambulab.BambuStudio, or a
`bambu-studio` on the PATH), with Bambu's own profiles for the printer that's connected: the machine profile for its
model and nozzle, a print profile for the quality picked, and the filament profile that matches the spool chosen in
the AMS (by the filament id the AMS reads off the spool's tag). Its profiles inherit from one another and the command
line wants each one whole, so they're flattened here first.

The command line can't draw the plate picture (it asks for an OpenGL version that doesn't exist and gives up), so
Sentinel draws its own from the sliced file's mesh and puts it in the file, where the printer's screen shows it.

Sending = an FTPS upload to the printer (port 990, user bblp + its access code). Bambu printers keep print files on
their SD card or USB stick: without one the upload is refused. Starting a print from here is left to the printer's
screen (newer firmware only takes that from Bambu's own apps unless Developer Mode is on, and someone should look
at the plate first anyway).
"""

from __future__ import annotations

import ftplib
import json
import os
import re
import shutil
import ssl
import subprocess
import threading
import time
import uuid
import zipfile
from typing import Any, Callable, Dict, List, Optional, Tuple
from xml.etree import ElementTree

from sentinel.logging_utils import app_logger

FLATPAK_APP = "com.bambulab.BambuStudio"
MODEL_TYPES = (".stl", ".3mf", ".obj", ".step", ".stp")
MAX_MODEL_BYTES = 200 * 1024 * 1024
SLICE_TIMEOUT = 20 * 60
JOBS_KEEP = 30
FTP_PORT = 990
QUALITIES = {  # page choice -> print profiles to try, best first ({m} = the printer model, like "X2D")
    "draft": ["0.28mm Extra Draft @BBL {m}", "0.24mm Standard @BBL {m}", "0.24mm Draft @BBL {m}"],
    "standard": [],  # (the printer's own default)
    "fine": ["0.12mm High Quality @BBL {m}", "0.12mm Fine @BBL {m}", "0.16mm High Quality @BBL {m}"],
}
QUALITY_WORDS = {"draft": "Draft (faster)", "standard": "Standard", "fine": "Fine (slower)"}
# Build plates, the usual one first (the X2D comes with the textured PEI plate): the first one the filament can use
# (its profile's temperature for that plate isn't 0) is the one sliced for.
PLATES = (("textured_plate_temp", "Textured PEI Plate"), ("hot_plate_temp", "High Temp Plate"),
          ("eng_plate_temp", "Engineering Plate"), ("supertack_plate_temp", "Supertack Plate"),
          ("cool_plate_temp", "Cool Plate"))


def plate_for(filament: Dict[str, Any]) -> str:
    for key, plate in PLATES:
        temps = filament.get(key)
        first = temps[0] if isinstance(temps, list) and temps else temps
        try:
            if float(first) > 0:
                return plate
        except (TypeError, ValueError):
            continue
    return PLATES[0][1]


# ---------------------------------------------------------------- Bambu Studio and its profiles
def find_studio(run: Callable[..., Any] = subprocess.run) -> Tuple[List[str], Optional[str]]:
    """(the command to run Bambu Studio, its BBL profiles folder), or ([], None) when it isn't installed."""
    exe = shutil.which("bambu-studio")
    if exe:
        here = os.path.dirname(os.path.realpath(exe))
        for root in (os.path.join(here, "..", "share", "BambuStudio", "profiles", "BBL"),
                     os.path.join(here, "resources", "profiles", "BBL")):
            if os.path.isdir(root):
                return [exe], os.path.realpath(root)
    if shutil.which("flatpak"):
        for scope in ("--user", "--system"):
            try:
                out = run(["flatpak", "info", scope, "--show-location", FLATPAK_APP], capture_output=True, text=True,
                          timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                continue
            root = os.path.join(out.stdout.strip(), "files", "share", "BambuStudio", "profiles", "BBL")
            if out.returncode == 0 and os.path.isdir(root):
                return ["flatpak", "run", scope, FLATPAK_APP], root
    return [], None


class Profiles:
    """Bambu's system profiles, flattened (each one with everything it inherits)."""

    def __init__(self, root: str) -> None:
        self.root = root
        self._raw: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for kind in ("machine", "process", "filament"):
            folder = os.path.join(root, kind)
            for name in os.listdir(folder) if os.path.isdir(folder) else []:
                if not name.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(folder, name), encoding="utf-8") as f:
                        data = json.load(f)
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and data.get("name"):
                    self._raw[(kind, str(data["name"]))] = data

    def has(self, kind: str, name: str) -> bool:
        return (kind, name) in self._raw

    def flat(self, kind: str, name: str, _depth: int = 0) -> Dict[str, Any]:
        data = self._raw[(kind, name)]
        parent = data.get("inherits")
        out = dict(self.flat(kind, parent, _depth + 1)) if parent and _depth < 20 and (kind, parent) in self._raw else {}
        out.update(data)
        out.pop("inherits", None)
        return out

    def machine(self, model: str, nozzle: str) -> Optional[str]:
        name = f"Bambu Lab {model} {nozzle} nozzle"
        return name if self.has("machine", name) else None

    def process(self, machine: str, model: str, quality: str) -> Optional[str]:
        for pattern in QUALITIES.get(quality, []):
            name = pattern.format(m=model)
            if self.has("process", name) and machine in (self.flat("process", name).get("compatible_printers") or []):
                return name
        default = self.flat("machine", machine).get("default_print_profile")
        return default if default and self.has("process", default) else None

    def filament(self, machine: str, filament_id: str, kind: str) -> Optional[str]:
        """The filament profile for a spool: the one with its id for this printer, else the generic one of its kind."""
        fits = []
        for (k, name), data in self._raw.items():
            if k == "filament" and str(data.get("instantiation", "true")) == "true" \
                    and machine in (data.get("compatible_printers") or []):
                fits.append(name)
        for name in fits:
            if filament_id and self.flat("filament", name).get("filament_id") == filament_id:
                return name
        generic = [n for n in fits if n.lower().startswith(f"generic {kind.lower()} ") or
                   n.lower().startswith(f"generic {kind.lower()}@")]
        return sorted(generic, key=len)[0] if generic else None


# ---------------------------------------------------------------- the picture of the plate
def read_3mf_mesh(path: str):
    """The sliced file's triangles, placed where they sit on the plate (numpy array n x 3 x 3), or None."""
    import numpy as np

    ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
    try:
        z = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile):
        return None
    meshes: Dict[Tuple[str, str], Any] = {}

    def load(part: str):
        try:
            root = ElementTree.fromstring(z.read(part.lstrip("/")))
        except (KeyError, ElementTree.ParseError):
            return
        for obj in root.iter("{%s}object" % ns["m"]):
            mesh = obj.find("m:mesh", ns)
            if mesh is not None:
                verts = np.array([[float(v.get("x")), float(v.get("y")), float(v.get("z"))]
                                  for v in mesh.find("m:vertices", ns)], dtype=np.float32)
                tris = np.array([[int(t.get("v1")), int(t.get("v2")), int(t.get("v3"))]
                                 for t in mesh.find("m:triangles", ns)], dtype=np.int64)
                meshes[(part, obj.get("id"))] = ("mesh", verts[tris] if len(tris) else np.zeros((0, 3, 3), np.float32))
            comps = obj.find("m:components", ns)
            if comps is not None:
                meshes[(part, obj.get("id"))] = ("comps", [  # (p:path, whichever production-extension version)
                    (next((v for k, v in c.attrib.items() if k.endswith("}path")), None) or part,
                     c.get("objectid"), _matrix(c.get("transform"))) for c in comps])

    main = "3D/3dmodel.model"
    load(main)
    for name in z.namelist():
        if name.startswith("3D/Objects/") and name.endswith(".model"):
            load("/" + name)
    try:
        root = ElementTree.fromstring(z.read(main))
    except (KeyError, ElementTree.ParseError):
        return None

    def tris_of(part: str, oid: str, depth: int = 0):
        item = meshes.get((part, oid)) or meshes.get(("/" + part.lstrip("/"), oid)) or meshes.get((main, oid))
        if item is None or depth > 8:
            return []
        if item[0] == "mesh":
            return [item[1]]
        out = []
        for cpart, cid, m in item[1]:
            for t in tris_of(cpart, cid, depth + 1):
                out.append(_apply(t, m))
        return out

    parts = []
    for item in root.iter("{%s}item" % ns["m"]):
        for t in tris_of(main, item.get("objectid")):
            parts.append(_apply(t, _matrix(item.get("transform"))))
    if not parts:
        return None
    return np.concatenate(parts)


def _matrix(text: Optional[str]):
    import numpy as np

    if not text:
        return np.eye(4, dtype=np.float32)
    v = [float(x) for x in text.split()]
    m = np.eye(4, dtype=np.float32)
    m[:3, 0], m[:3, 1], m[:3, 2], m[:3, 3] = v[0:3], v[3:6], v[6:9], v[9:12]
    return m


def _apply(tris, m):
    flat = tris.reshape(-1, 3)
    return (flat @ m[:3, :3].T + m[:3, 3]).reshape(-1, 3, 3)


def render_preview(tris, color: str = "#00d0d0", size: int = 512):
    """A shaded three-quarter view of the part (RGBA picture as a numpy array, transparent background)."""
    import cv2
    import numpy as np

    if tris is None or not len(tris):
        return None
    if len(tris) > 400_000:  # (big meshes: every other triangle still draws the shape)
        tris = tris[:: int(np.ceil(len(tris) / 400_000))]
    pts = tris.reshape(-1, 3)
    centre = (pts.max(0) + pts.min(0)) / 2
    p = pts - centre
    yaw, pitch = np.radians(-35.0), np.radians(30.0)
    rz = np.array([[np.cos(yaw), -np.sin(yaw), 0], [np.sin(yaw), np.cos(yaw), 0], [0, 0, 1]])
    rx = np.array([[1, 0, 0], [0, np.cos(pitch), -np.sin(pitch)], [0, np.sin(pitch), np.cos(pitch)]])
    v = (p @ rz.T) @ rx.T  # x right, y into the screen, z up
    sx, sy, depth = v[:, 0], -v[:, 2], v[:, 1]
    span = max(np.ptp(sx), np.ptp(sy), 1e-6)
    scale = size * 0.86 / span
    xy = np.stack([(sx - (sx.max() + sx.min()) / 2) * scale + size / 2,
                   (sy - (sy.max() + sy.min()) / 2) * scale + size / 2], axis=1).reshape(-1, 3, 2)
    world = (tris - centre) @ rz.T @ rx.T
    normals = np.cross(world[:, 1] - world[:, 0], world[:, 2] - world[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    keep = lengths > 1e-12
    normals[keep] /= lengths[keep, None]
    facing = normals[:, 1] < 0  # (towards the viewer, who looks along +y)
    light = np.array([-0.45, -0.75, 0.5])
    light /= np.linalg.norm(light)
    shade = np.clip(np.abs(normals @ light), 0, 1) * 0.65 + 0.35
    order = np.argsort(-depth.reshape(-1, 3).mean(1))  # far ones first
    rgb = np.array([int(color[i:i + 2], 16) for i in (5, 3, 1)], dtype=np.float32)  # (BGR)
    if rgb.max() < 60:  # a black spool: draw it a dark grey so its shape still shows
        rgb = np.array([70, 70, 74], dtype=np.float32)
    ss = 2
    img = np.zeros((size * ss, size * ss, 4), np.uint8)
    poly = np.round(xy * ss).astype(np.int32)
    for i in order:
        if not keep[i] or not facing[i]:
            continue
        c = rgb * shade[i]
        cv2.fillConvexPoly(img, poly[i], (int(c[0]), int(c[1]), int(c[2]), 255), lineType=cv2.LINE_AA)
    return cv2.resize(img, (size, size), interpolation=cv2.INTER_AREA)


def add_plate_picture(path_3mf: str, png: bytes) -> None:
    """Put the plate picture in the print file (the printer's screen shows Metadata/plate_1.png in its file list)."""
    tmp = path_3mf + ".tmp"
    with zipfile.ZipFile(path_3mf) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            if item.filename not in ("Metadata/plate_1.png", "Metadata/plate_1_small.png"):
                dst.writestr(item, src.read(item.filename))
        dst.writestr("Metadata/plate_1.png", png)
    os.replace(tmp, path_3mf)


# ---------------------------------------------------------------- the printer's storage
class _ImplicitFTPS(ftplib.FTP_TLS):
    """FTPS with TLS from the first byte (port 990), reusing the TLS session for data (the printer insists)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


def upload(host: str, code: str, local: str, remote: str, timeout: float = 60.0) -> Tuple[bool, str]:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # (Bambu's own device certificate: the access code is the check)
    ftp = _ImplicitFTPS(context=ctx, timeout=timeout)
    try:
        ftp.connect(host, FTP_PORT)
        ftp.login("bblp", code)
        ftp.prot_p()
        with open(local, "rb") as f:
            ftp.storbinary("STOR " + remote, f)
        return True, ""
    except ftplib.error_perm as e:
        if str(e).startswith("553"):
            return False, ("The printer had nowhere to put the file. Bambu printers keep print files on a USB stick "
                           "(or SD card): put one in the printer and try again.")
        return False, f"The printer refused the file ({str(e)[:80]})."
    except (OSError, EOFError, ftplib.Error) as e:
        return False, f"Couldn't reach the printer to send the file ({type(e).__name__})."
    finally:
        try:
            ftp.close()
        except (OSError, AttributeError):
            pass


# ---------------------------------------------------------------- slicing jobs
def safe_name(name: str) -> str:
    base = re.sub(r"\.(stl|3mf|obj|step|stp)$", "", os.path.basename(name or ""), flags=re.I)
    base = re.sub(r"[^A-Za-z0-9 _\-]+", "", base).strip()[:60]
    return re.sub(r"\s+", " ", base) or "model"


class Slicer:
    """Slicing jobs for the page and Telegram: one model each, re-sliced when the choices change."""

    def __init__(self, folder: str, printer: Any, find: Callable[[], Tuple[List[str], Optional[str]]] = find_studio,
                 send: Callable[..., Tuple[bool, str]] = upload) -> None:
        self.folder = os.path.join(folder, "printer3d", "jobs")
        self.printer = printer
        self._find = find
        self._send = send
        self._lock = threading.Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._studio: Optional[Tuple[List[str], Optional[str]]] = None
        self._profiles: Optional[Profiles] = None
        self._run = subprocess.run

    def studio(self) -> Tuple[List[str], Optional[Profiles]]:
        if self._studio is None or not self._studio[0]:
            self._studio = self._find()
            self._profiles = Profiles(self._studio[1]) if self._studio[1] else None
        return self._studio[0], self._profiles

    def available(self) -> Tuple[bool, str]:
        cmd, profiles = self.studio()
        if not cmd or profiles is None:
            return False, "Bambu Studio isn't installed on this computer (Help: 3D printer)."
        return True, ""

    # ---- what can be chosen
    def options(self) -> Dict[str, Any]:
        view = self.printer.view()
        slots = []
        for unit in (view.get("filament") or {}).get("units", []):
            for s in unit["slots"]:
                if not s["empty"]:
                    slots.append({"id": f"{unit['id']}-{s['slot'] - 1}", "label": s["brand"] or s["type"],
                                  "color": s["color"], "type": s["type"], "active": s["active"],
                                  "where": f"{unit['name']} slot {s['slot']}"})
        return {"qualities": [[k, w] for k, w in QUALITY_WORDS.items()],  # (a list: JSON objects lose their order)
                "slots": slots, "available": self.available()[0]}

    def _spool(self, slot_id: str) -> Dict[str, str]:
        state = self.printer.state()
        units = ((state.get("ams") or {}).get("ams")) or []
        want = slot_id.split("-") if re.fullmatch(r"\d+-\d+", slot_id or "") else None
        first = None
        for unit in units:
            for tray in unit.get("tray") or []:
                if not tray.get("tray_type"):
                    continue
                spool = {"filament_id": str(tray.get("tray_info_idx") or ""), "type": str(tray.get("tray_type")),
                         "name": str(tray.get("tray_sub_brands") or tray.get("tray_type")),
                         "color": "#" + str(tray.get("tray_color") or "00D0D0")[:6],
                         "slot": f"{unit.get('id')}-{tray.get('id')}"}
                first = first or spool
                if want and str(unit.get("id")) == want[0] and str(tray.get("id")) == want[1]:
                    return spool
        return first or {"filament_id": "", "type": "PLA", "name": "PLA", "color": "#00D0D0", "slot": ""}

    # ---- jobs
    def new_job(self, data: bytes, filename: str, who: str = "") -> Tuple[bool, str]:
        ext = os.path.splitext(filename or "")[1].lower()
        if ext not in MODEL_TYPES:
            return False, "Send a 3D model: an .stl, .3mf, .obj or .step file."
        if not data or len(data) > MAX_MODEL_BYTES:
            return False, "That file is empty or too big (200 MB at most)."
        ok, why = self.available()
        if not ok:
            return False, why
        if not self.printer.configured():
            return False, "No 3D printer is connected yet."
        job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        folder = os.path.join(self.folder, job_id)
        os.makedirs(folder, exist_ok=True)
        model = os.path.join(folder, "model" + ext)
        with open(model, "wb") as f:
            f.write(data)
        job = {"id": job_id, "name": safe_name(filename), "model": model, "folder": folder, "who": who,
               "created": time.time(), "state": "new", "message": "", "options": {}, "result": None, "sent": None}
        with self._lock:
            self._jobs[job_id] = job
        self._tidy()
        app_logger.log("info", "slicer_job_new", size=len(data), kind=ext, component="slicer", action="new")
        return True, job_id

    def job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            return None if job is None else {k: v for k, v in job.items() if k not in ("model", "folder")}

    def preview_path(self, job_id: str) -> Optional[str]:
        with self._lock:
            job = self._jobs.get(job_id)
        path = os.path.join(job["folder"], "preview.png") if job else None
        return path if path and os.path.isfile(path) else None

    def preview_jpeg(self, job_id: str) -> Optional[bytes]:
        """The preview on a dark background, for Telegram (which shows a transparent PNG on white)."""
        import cv2
        import numpy as np

        path = self.preview_path(job_id)
        img = cv2.imread(path, cv2.IMREAD_UNCHANGED) if path else None
        if img is None or img.ndim != 3 or img.shape[2] != 4:
            return None
        h, w = img.shape[:2]
        ys = np.linspace(0, 1, h)[:, None, None]
        back = (np.array([40, 30, 10]) * (1 - ys) + np.array([22, 17, 8]) * ys) * np.ones((h, w, 3))
        alpha = img[:, :, 3:4] / 255.0
        out = (img[:, :, :3] * alpha + back * (1 - alpha)).astype(np.uint8)
        ok, buf = cv2.imencode(".jpg", out, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        return buf.tobytes() if ok else None

    def slice(self, job_id: str, quality: str = "standard", supports: bool = False, slot: str = "",
              wait: bool = False) -> Tuple[bool, str]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False, "That model has gone (they're kept for a while only). Send it again."
            if job["state"] in ("slicing", "sending"):
                return False, "Still working on it."
            job.update(state="slicing", message="Slicing…", result=None, sent=None,
                       options={"quality": quality if quality in QUALITIES else "standard",
                                "supports": bool(supports), "slot": slot})
        thread = threading.Thread(target=self._slice, args=(job,), name="slicer", daemon=True)
        thread.start()
        if wait:
            thread.join()
        return True, "Slicing…"

    def _slice(self, job: Dict[str, Any]) -> None:
        started = time.time()
        try:
            result, message = self._do_slice(job)
        except Exception as e:  # (a slicing job must always finish one way or the other)
            result, message = None, f"Slicing went wrong ({type(e).__name__})."
            app_logger.log("error", "slicer_failed", error=str(e)[:300], component="slicer", action="slice")
        with self._lock:
            job.update(state="ready" if result else "failed", message=message, result=result)
        app_logger.log("info", "slicer_done", ok=bool(result), seconds=round(time.time() - started, 1),
                       component="slicer", action="slice")

    def _do_slice(self, job: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
        cmd, profiles = self.studio()
        if not cmd or profiles is None:
            return None, "Bambu Studio isn't installed on this computer."
        state = self.printer.state()
        model = self.printer._model()
        nozzle = str(state.get("nozzle_diameter") or "0.4")
        machine = profiles.machine(model, nozzle) if model else None
        if machine is None:
            return None, f"Bambu Studio has no profile for this printer ({model or 'unknown model'}, {nozzle} mm nozzle)."
        opts = job["options"]
        process = profiles.process(machine, model, opts["quality"])
        spool = self._spool(opts.get("slot", ""))
        filament = profiles.filament(machine, spool["filament_id"], spool["type"])
        if process is None or filament is None:
            return None, "Bambu Studio's profiles don't cover this printer and filament."
        folder = job["folder"]
        out = os.path.join(folder, "out")
        shutil.rmtree(out, ignore_errors=True)
        os.makedirs(out)
        process_data = profiles.flat("process", process)
        filament_data = profiles.flat("filament", filament)
        bed = plate_for(filament_data)
        process_data["curr_bed_type"] = bed
        if opts["supports"]:
            process_data.update({"enable_support": "1", "support_type": "tree(auto)"})
        else:
            process_data["enable_support"] = "0"
        files = {"machine.json": profiles.flat("machine", machine), "process.json": process_data,
                 "filament.json": filament_data}
        for name, data in files.items():
            with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                json.dump(data, f)
        target = job["name"].replace(" ", "_") + ".gcode.3mf"
        args = cmd + ["--orient", "1", "--arrange", "1",
                      "--load-settings", f"{folder}/machine.json;{folder}/process.json",
                      "--load-filaments", f"{folder}/filament.json", "--slice", "0",
                      "--export-3mf", target, "--outputdir", out, job["model"]]
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        try:
            proc = self._run(["nice", "-n", "10"] + args, capture_output=True, text=True, timeout=SLICE_TIMEOUT,
                             cwd=folder, env=env)
        except subprocess.TimeoutExpired:
            return None, "Slicing took too long (over 20 minutes)."
        try:
            with open(os.path.join(out, "result.json"), encoding="utf-8") as f:
                result = json.load(f)
        except (OSError, ValueError):
            app_logger.log("warning", "slicer_no_result", code=proc.returncode, tail=(proc.stderr or "")[-300:],
                           component="slicer", action="slice")
            return None, "Bambu Studio couldn't slice that model."
        path = os.path.join(out, target)
        if int(result.get("return_code", -1)) != 0 or not os.path.isfile(path):
            why = str(result.get("error_string") or "").strip()
            return None, "Bambu Studio couldn't slice that model" + (f": {why}" if why else ".")
        plate = (result.get("sliced_plates") or [{}])[0]
        grams = sum(float(f.get("total_used_g") or 0) for f in plate.get("filaments") or [])
        minutes = float(plate.get("total_predication") or 0) / 60
        box = ((plate.get("objects") or [{}])[0]).get("bbox") or {}
        try:
            import cv2

            picture = render_preview(read_3mf_mesh(path), spool["color"])
            if picture is not None:
                ok, png = cv2.imencode(".png", picture)
                if ok:
                    with open(os.path.join(folder, "preview.png"), "wb") as f:
                        f.write(png.tobytes())
                    add_plate_picture(path, png.tobytes())
        except Exception as e:  # (no picture is no reason to fail the slice)
            app_logger.log("warning", "slicer_preview_failed", error=str(e)[:200], component="slicer", action="slice")
        warning = str(plate.get("warning_message") or "").strip()
        return {"file": target, "path": path, "minutes": round(minutes), "grams": round(grams, 1),
                "size_mm": [round(float(box.get(k) or 0)) for k in ("width", "depth", "height")],
                "process": process, "filament": spool["name"], "color": spool["color"],
                "colour": colour_name(spool["color"]),
                "spool": spool["slot"], "plate": bed, "warning": warning[:200]}, "Ready."

    def send(self, job_id: str) -> Tuple[bool, str]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job["state"] != "ready" or not job.get("result"):
                return False, "Slice it first."
            job["state"] = "sending"
        cfg = self.printer.config
        ok, why = self._send(cfg.get("host", ""), cfg.get("code", ""), job["result"]["path"], job["result"]["file"])
        with self._lock:
            job["state"] = "ready"
            if ok:
                job["sent"] = time.time()
        app_logger.log("info", "slicer_sent", ok=ok, component="slicer", action="send")
        if not ok:
            return False, why
        return True, (f"It's on the printer as {job['result']['file']}. When the plate is clear, start it from the "
                      f"printer's screen: Files, then {job['result']['file']}.")

    def _tidy(self) -> None:
        """Keep the newest jobs' files only."""
        try:
            names = sorted(n for n in os.listdir(self.folder) if re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", n))
        except OSError:
            return
        for name in names[:-JOBS_KEEP]:
            shutil.rmtree(os.path.join(self.folder, name), ignore_errors=True)
            with self._lock:
                self._jobs.pop(name, None)


def describe(result: Dict[str, Any]) -> str:
    """"About 1 h 12 min and 18 g of PLA Basic (40 x 40 x 22 mm)"."""
    from sentinel.engine.printer3d import minutes_words

    w, d, h = (result.get("size_mm") or [0, 0, 0])[:3]
    colour = f"{result['colour']} " if result.get("colour") else ""
    return (f"About {minutes_words(result['minutes'])} and {result['grams']:g} g of {colour}{result['filament']}"
            + (f" ({w} x {d} x {h} mm)" if h else "") + ".")



COLOURS = {"black": (20, 20, 20), "white": (245, 245, 245), "grey": (128, 128, 128), "silver": (190, 190, 195),
           "red": (200, 30, 30), "orange": (240, 130, 20), "yellow": (245, 215, 30), "green": (40, 160, 60),
           "dark green": (20, 80, 40), "blue": (30, 90, 200), "light blue": (110, 180, 230), "navy": (20, 30, 90),
           "purple": (120, 50, 160), "pink": (240, 140, 180), "brown": (110, 70, 40), "beige": (220, 200, 160)}


def colour_name(hex_colour: str) -> str:
    """"#FFFFFF" -> "white": the nearest everyday colour name for a spool."""
    h = (hex_colour or "").lstrip("#")
    if not re.fullmatch(r"[0-9A-Fa-f]{6}", h):
        return ""
    rgb = tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    return min(COLOURS, key=lambda n: sum((a - b) ** 2 for a, b in zip(rgb, COLOURS[n])))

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


NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                "ten": 10, "a couple of": 2, "a couple": 2, "a pair of": 2, "a dozen": 12}
_NUM = r"(\d{1,3}|" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + ")"
INFILL_PATTERNS = {"3d honeycomb": "3dhoneycomb", "adaptive cubic": "adaptivecubic", "gyroid": "gyroid", "grid": "grid",
                   "honeycomb": "honeycomb", "lightning": "lightning", "cubic": "cubic", "triangles": "triangles",
                   "rectilinear": "rectilinear", "concentric": "concentric", "crosshatch": "crosshatch"}


def _number(word: str) -> int:
    return int(word) if word.isdigit() else NUMBER_WORDS.get(word, 1)


def parse_request(text: str, slots: List[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """Print settings said in plain words ("fuzzy skin, 20% infill, black, 2 copies, a bit bigger") -> slicer
    settings, size, copies, quality, supports and spool, plus what was understood, to say back."""
    t = " " + re.sub(r"(?<!\d)[.,;:!?](?!\d)", " ", (text or "").lower()).replace("-", " ") + " "
    t = re.sub(r"\s+", " ", t)
    out: Dict[str, Any] = {"settings": {}, "scale": 1.0, "copies": 1, "quality": None, "supports": None,
                           "slot": None, "said": [], "missing": ""}
    settings, said = out["settings"], out["said"]
    if re.search(r"\b(?:no|without) fuzz", t):
        settings["fuzzy_skin"] = "none"
    elif re.search(r"\bfuzz(?:y|ie)\b", t):
        everywhere = re.search(r"fuzz\w* (?:skin )?(?:everywhere|all over|inside too|on the inside|on all walls)", t)
        settings["fuzzy_skin"] = "all" if everywhere else "external"
        said.append("fuzzy skin" + (" everywhere" if everywhere else ""))
    m = re.search(r"(\d{1,3}) ?(?:%|percent) (?:infill|fill)\b|\b(?:infill|fill) (?:of |at |to |is )?(\d{1,3}) ?(?:%|percent)?",
                  t)
    if m:
        n = max(0, min(100, int(m.group(1) or m.group(2))))
        settings["sparse_infill_density"] = f"{n}%"
        said.append(f"{n}% infill")
    for words, value in INFILL_PATTERNS.items():
        if re.search(rf"\b{words}\b", t) and (" infill" in t or " fill" in t or words in ("gyroid", "lightning")):
            settings["sparse_infill_pattern"] = value
            said.append(f"{words} infill")
            break
    m = re.search(rf"\b{_NUM} (?:walls?|perimeters?|wall loops?)\b|\b(?:walls?|perimeters?) (?:of |to |at )?(\d{{1,2}})\b", t)
    if m:
        n = max(1, min(20, _number(m.group(1) or m.group(2))))
        settings["wall_loops"] = str(n)
        said.append(f"{n} walls")
    if re.search(r"\b(?:strong(?:er)?|sturdy|sturdier|tough(?:er)?|beefy|beefier)\b", t):
        settings.setdefault("wall_loops", "4")
        settings.setdefault("sparse_infill_density", "35%")
        said.append(f"stronger ({settings['wall_loops']} walls, {settings['sparse_infill_density']} infill)")
    if re.search(r"\b(?:no|without) (?:a )?brim\b", t):
        settings["brim_type"] = "no_brim"
    elif re.search(r"\b(?:mouse|brim) ears\b", t):
        settings["brim_type"] = "brim_ears"
        said.append("brim ears")
    elif re.search(r"\bbrim\b", t):
        settings["brim_type"] = "outer_only"
        said.append("a brim")
    if re.search(r"\b(?:no|without) supports?\b", t):
        out["supports"] = False
    elif re.search(r"\b(?:normal|regular|grid) supports?\b", t):
        out["supports"] = True
        settings["support_type"] = "normal(auto)"
        said.append("normal supports")
    elif re.search(r"\b(?:tree )?supports?\b|\bsupported\b", t):
        out["supports"] = True
        said.append("supports")
    if re.search(r"\biron(?:ing|ed)?\b|\bsmooth(?:er)? tops?\b", t):
        settings["ironing_type"] = "top"
        said.append("ironing on top")
    if re.search(r"\b(?:vase|spiral)(?: mode)?\b", t):
        settings["spiral_mode"] = "1"
        said.append("vase mode")
    if re.search(r"\b(?:draft|fast|faster|quick|quickly|rough)\b", t):
        out["quality"] = "draft"
        said.append("draft quality")
    elif re.search(r"\b(?:fine|high quality|detailed|best quality|smooth(?! tops?\b))\b", t):
        out["quality"] = "fine"
        said.append("fine quality")
    elif re.search(r"\bstandard\b", t):
        out["quality"] = "standard"
    scale = 1.0
    m = re.search(r"(\d{1,3}) ?(?:%|percent) (bigger|larger|smaller)\b", t)
    if m:
        scale = 1 + int(m.group(1)) / 100 * (-1 if m.group(2) == "smaller" else 1)
    elif re.search(r"\b(?:scale(?:d)?|size(?:d)?|resize(?:d)?) (?:it )?(?:to |at |by )?(\d{1,3}) ?(?:%|percent)", t):
        scale = int(re.search(r"\b(?:scale(?:d)?|size(?:d)?|resize(?:d)?) (?:it )?(?:to |at |by )?(\d{1,3}) ?(?:%|percent)",
                              t).group(1)) / 100
    elif re.search(r"\bhalf (?:the )?size\b|\bhalf as big\b", t):
        scale = 0.5
    elif re.search(r"\b(?:double|twice) (?:the )?size\b|\btwice as big\b", t):
        scale = 2.0
    elif re.search(r"\b(\d(?:\.\d+)?) ?(?:x|times) (?:bigger|larger|the size|size)\b", t):
        scale = float(re.search(r"\b(\d(?:\.\d+)?) ?(?:x|times) (?:bigger|larger|the size|size)\b", t).group(1))
    elif re.search(r"\ba (?:little|bit|touch) (?:bigger|larger)\b", t):
        scale = 1.1
    elif re.search(r"\ba (?:little|bit|touch) smaller\b", t):
        scale = 0.9
    scale = max(0.1, min(5.0, scale))
    if abs(scale - 1) > 1e-6:
        out["scale"] = round(scale, 3)
        said.append(f"{round(scale * 100)}% size")
    m = re.search(rf"\b{_NUM} (?:copies|copy|of them|times over)\b|\bx ?(\d{{1,2}})\b", t)
    if m:
        n = max(1, min(20, _number(m.group(1) or m.group(2))))
        if n > 1:
            out["copies"] = n
            said.append(f"{n} copies")
    best, best_score = None, 0
    for s in slots:
        score = 0
        colour = colour_name(s.get("color") or "")
        if colour and re.search(rf"\b{re.escape(colour)}\b", t):
            score += 2
        if s.get("type") and re.search(rf"\b{re.escape(s['type'].lower())}\b", t):
            score += 1
        if s.get("label") and re.search(rf"\b{re.escape(s['label'].lower())}\b", t):
            score += 3
        if score > best_score:
            best, best_score = s, score
    if best is not None:
        out["slot"] = best["id"]
        said.append(f"{colour_name(best.get('color') or '')} {best.get('label') or best.get('type')}".strip())
    else:
        wanted = next((c for c in sorted(COLOURS, key=len, reverse=True) if re.search(rf"\b{c}\b", t)), "")
        if wanted:
            out["missing"] = wanted
    return out


def _norm(name: str) -> str:
    t = re.sub(r"[_\-]+", " ", (name or "").lower())
    t = re.sub(r"\b(?:the|my|a|an|one|another|of those|again|model|file|stl)\b", " ", t)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", "", t)).strip()


class Slicer:
    """Slicing jobs for the page, Telegram and Jarvis: one model each, re-sliced when the choices change. Every model
    sent is kept in a small library (printer3d/models/<name>/) so it can be printed again by name."""

    def __init__(self, folder: str, printer: Any, find: Callable[[], Tuple[List[str], Optional[str]]] = find_studio,
                 send: Callable[..., Tuple[bool, str]] = upload) -> None:
        # (absolute: Bambu Studio runs from inside a job's folder, and Sentinel's own folder is often given relative)
        self.folder = os.path.abspath(os.path.join(folder, "printer3d", "jobs"))
        self.models_dir = os.path.abspath(os.path.join(folder, "printer3d", "models"))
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
                                  "color": s["color"], "colour": colour_name(s["color"]), "type": s["type"],
                                  "active": s["active"], "where": f"{unit['name']} slot {s['slot']}"})
        return {"qualities": [[k, w] for k, w in QUALITY_WORDS.items()],  # (a list: JSON objects lose their order)
                "slots": slots, "available": self.available()[0],
                "models": [{"id": m["id"], "name": m["name"]} for m in self.models()[:12]]}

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

    # ---- the models library
    def models(self) -> List[Dict[str, Any]]:
        out = []
        try:
            names = os.listdir(self.models_dir)
        except OSError:
            return []
        for name in names:
            try:
                with open(os.path.join(self.models_dir, name, "meta.json"), encoding="utf-8") as f:
                    meta = json.load(f)
                if isinstance(meta, dict) and meta.get("id") == name:
                    out.append(meta)
            except (OSError, ValueError):
                continue
        return sorted(out, key=lambda m: -float(m.get("used") or m.get("added") or 0))

    def _keep_model(self, data: bytes, name: str, ext: str) -> str:
        mid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50] or "model"
        folder = os.path.join(self.models_dir, mid)
        os.makedirs(folder, exist_ok=True)
        for old in os.listdir(folder):
            if old.startswith("model."):
                os.remove(os.path.join(folder, old))
        with open(os.path.join(folder, "model" + ext), "wb") as f:
            f.write(data)
        now = time.time()
        self._write_meta({"id": mid, "name": name, "ext": ext, "added": now, "used": now, "size": len(data)})
        return mid

    def _write_meta(self, meta: Dict[str, Any]) -> None:
        path = os.path.join(self.models_dir, meta["id"], "meta.json")
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(meta, f)
        os.replace(path + ".tmp", path)

    def find_model(self, words: str) -> Optional[Dict[str, Any]]:
        """A kept model by (roughly) its name: "the shelf bracket" -> "Shelf_bracket_v2"."""
        return self.match_model(words)[0]

    def match_model(self, words: str) -> Tuple[Optional[Dict[str, Any]], float]:
        """(the kept model nearest these words, how sure: 0-1), or (None, 0) when none is close enough."""
        import difflib

        want = _norm(words)
        if not want:
            return None, 0.0
        best, best_score = None, 0.0
        for meta in self.models():
            have = _norm(meta["name"])
            if not have:
                continue
            score = difflib.SequenceMatcher(None, want, have).ratio()
            if want == have:
                score = 1.0
            elif set(want.split()) <= set(have.split()):
                score = max(score, 0.85)
            elif set(re.sub(r"\d+", "", have).split()) and set(re.sub(r"\d+", "", have).split()) <= set(want.split()):
                score = max(score, 0.8)
            if score > best_score:
                best, best_score = meta, score
        return (best, best_score) if best_score >= 0.72 else (None, 0.0)

    def keep(self, data: bytes, filename: str) -> Tuple[bool, str]:
        """Only keep a model in the library (Claude slices it, not Sentinel): (True, its id) or (False, why)."""
        ext = os.path.splitext(filename or "")[1].lower()
        if ext not in MODEL_TYPES:
            return False, "Send a 3D model: an .stl, .3mf, .obj or .step file."
        if not data or len(data) > MAX_MODEL_BYTES:
            return False, "That file is empty or too big (200 MB at most)."
        mid = self._keep_model(data, safe_name(filename), ext)
        app_logger.log("info", "slicer_model_kept", size=len(data), kind=ext, component="slicer", action="keep")
        return True, mid

    def model_file(self, model_id: str) -> str:
        meta = next((m for m in self.models() if m["id"] == model_id), None)
        return os.path.join(self.models_dir, model_id, "model" + (meta or {}).get("ext", ".stl"))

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
        name = safe_name(filename)
        mid = self._keep_model(data, name, ext)
        app_logger.log("info", "slicer_job_new", size=len(data), kind=ext, component="slicer", action="new")
        return self._job_for(mid, who)

    def job_from_model(self, model_id: str, who: str = "") -> Tuple[bool, str]:
        meta = next((m for m in self.models() if m["id"] == model_id), None)
        if meta is None:
            return False, "I don't have that model any more: send it again."
        if not self.printer.configured():
            return False, "No 3D printer is connected yet."
        return self._job_for(model_id, who)

    def _job_for(self, model_id: str, who: str) -> Tuple[bool, str]:
        meta = next(m for m in self.models() if m["id"] == model_id)
        meta["used"] = time.time()
        self._write_meta(meta)
        job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        folder = os.path.join(self.folder, job_id)
        os.makedirs(folder, exist_ok=True)
        job = {"id": job_id, "name": meta["name"], "model_id": model_id,
               "model": os.path.join(self.models_dir, model_id, "model" + meta["ext"]), "folder": folder, "who": who,
               "created": time.time(), "state": "new", "message": "", "options": {}, "result": None, "sent": None,
               "started": None}
        with self._lock:
            self._jobs[job_id] = job
        self._tidy()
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

    def slice(self, job_id: str, quality: Optional[str] = None, supports: Optional[bool] = None, slot: str = "",
              words: str = "", wait: bool = False) -> Tuple[bool, str]:
        """Slice (again) with these choices; ``words`` = anything said in plain words, which wins over the rest."""
        asked = parse_request(words, self.options()["slots"]) if words.strip() else parse_request("")
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False, "That model has gone (they're kept for a while only). Send it again."
            if job["state"] in ("slicing", "sending"):
                return False, "Still working on it."
            q = asked["quality"] or (quality if quality in QUALITIES else "standard")
            job.update(state="slicing", message="Slicing…", result=None, sent=None, started=None,
                       options={"quality": q,
                                "supports": asked["supports"] if asked["supports"] is not None else bool(supports),
                                "slot": asked["slot"] or slot, "words": words.strip()[:300],
                                "settings": asked["settings"], "scale": asked["scale"], "copies": asked["copies"],
                                "said": asked["said"], "missing": asked["missing"]})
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
        if result and job.get("model_id"):  # (remembered: "print it again" means these settings)
            meta = next((m for m in self.models() if m["id"] == job["model_id"]), None)
            if meta is not None:
                opts = job["options"]
                meta["last"] = {"words": opts.get("words", ""), "slot": result.get("spool", ""),
                                "quality": opts.get("quality"), "supports": opts.get("supports")}
                self._write_meta(meta)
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
        if not os.path.isfile(job["model"]):
            return None, "The model file has gone: send it again."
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
        process_data.update(opts.get("settings") or {})
        files = {"machine.json": profiles.flat("machine", machine), "process.json": process_data,
                 "filament.json": filament_data}
        for name, data in files.items():
            with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                json.dump(data, f)
        target = job["name"].replace(" ", "_") + ".gcode.3mf"
        scale = float(opts.get("scale") or 1.0)
        copies = max(1, min(20, int(opts.get("copies") or 1)))
        args = cmd + ["--orient", "1", "--arrange", "1",
                      "--load-settings", f"{folder}/machine.json;{folder}/process.json",
                      "--load-filaments", f"{folder}/filament.json"]
        if abs(scale - 1) > 1e-6:
            args += ["--scale", f"{scale:g}"]
        args += ["--slice", "0", "--export-3mf", target, "--outputdir", out] + [job["model"]] * copies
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
            if copies > 1 and "fit" in why.lower():
                why += f" ({copies} copies may not fit on the plate)"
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
                "colour": colour_name(spool["color"]), "copies": copies, "said": list(opts.get("said") or []),
                "missing": opts.get("missing") or "",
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
        if not getattr(self.printer, "can_start", True):
            return True, (f"It's on the printer's USB stick as {job['result']['file']}: start it on the printer's "
                          f"screen (Files).")
        return True, f"It's on the printer as {job['result']['file']}."

    def start(self, job_id: str) -> Tuple[bool, str]:
        """Start a sent print (whoever asks has seen the plate is clear: the page and Telegram show it first)."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or not job.get("result"):
                return False, "That print has gone: slice it again."
            if not job.get("sent"):
                return False, "Send it to the printer first."
            if job.get("started") and time.time() - job["started"] < 600:
                return False, "It was started already."
        result = job["result"]
        md5 = ""
        try:
            with zipfile.ZipFile(result["path"]) as z:
                md5 = z.read("Metadata/plate_1.gcode.md5").decode("ascii", "ignore").strip()
        except (OSError, KeyError, zipfile.BadZipFile):
            pass
        ok, message = self.printer.start_print(result["file"], result.get("spool") or "", md5, job["name"])
        if ok:
            with self._lock:
                job["started"] = time.time()
        app_logger.log("info", "slicer_start", ok=ok, component="slicer", action="start")
        return ok, message

    def _tidy(self) -> None:
        """Keep the newest jobs' files only (the models themselves stay in the library)."""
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
    copies = int(result.get("copies") or 1)
    return (f"About {minutes_words(result['minutes'])} and {result['grams']:g} g of {colour}{result['filament']}"
            + (f" for {copies} copies" if copies > 1 else "") + (f" ({w} x {d} x {h} mm)" if h else "") + ".")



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

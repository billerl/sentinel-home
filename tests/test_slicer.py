import _test_env  # noqa: F401  (keeps tests off the production log)

import ftplib
import json
import os
import tempfile
import unittest
import zipfile
from unittest import mock

import numpy as np

from sentinel.engine import slicer
from sentinel.engine.print_chat import PrintChat
from sentinel.engine.slicer import (Profiles, Slicer, add_plate_picture, colour_name, describe, parse_request,
                                    plate_for, read_3mf_mesh, render_preview, safe_name)

CUBE_MODEL = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
 xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">
 <resources>
  <object id="1" type="model"><mesh>
   <vertices>{verts}</vertices>
   <triangles>{tris}</triangles>
  </mesh></object>
 </resources>
</model>"""
MAIN_MODEL = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
 xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">
 <resources>
  <object id="2" type="model"><components>
   <component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>
  </components></object>
 </resources>
 <build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 100 120 10"/></build>
</model>"""


def cube_3mf(path, size=20.0):
    """A sliced-file-shaped 3MF: the mesh in its own part, placed on the plate by the build item (like Bambu's)."""
    h = size / 2
    verts = [(x, y, z) for x in (-h, h) for y in (-h, h) for z in (-h, h)]
    faces = [(0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5)]
    tris = []
    for a, b, c, d in faces:
        tris += [(a, b, c), (a, c, d)]
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", MAIN_MODEL)
        z.writestr("3D/Objects/object_1.model", CUBE_MODEL.format(
            verts="".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts),
            tris="".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)))
        z.writestr("Metadata/plate_1.gcode", "; gcode")


def profile_tree():
    """A tiny copy of Bambu's profile folders: inheritance, a default print profile, filament ids on the base."""
    root = tempfile.mkdtemp()
    files = {
        "machine/common.json": {"name": "fdm_common", "type": "machine", "printable_area": ["0x0", "250x250"]},
        "machine/m.json": {"name": "Bambu Lab X9 0.4 nozzle", "inherits": "fdm_common", "nozzle_diameter": ["0.4"],
                           "default_print_profile": "0.20mm Standard @BBL X9"},
        "process/base.json": {"name": "process_base", "layer_height": "0.2", "enable_support": "0"},
        "process/std.json": {"name": "0.20mm Standard @BBL X9", "inherits": "process_base",
                             "compatible_printers": ["Bambu Lab X9 0.4 nozzle"]},
        "process/fine.json": {"name": "0.12mm High Quality @BBL X9", "inherits": "process_base", "layer_height": "0.12",
                              "compatible_printers": ["Bambu Lab X9 0.4 nozzle"]},
        "filament/base.json": {"name": "Bambu PLA Basic @base", "filament_id": "GFA00", "instantiation": "false"},
        "filament/pla.json": {"name": "Bambu PLA Basic @BBL X9", "inherits": "Bambu PLA Basic @base",
                              "compatible_printers": ["Bambu Lab X9 0.4 nozzle"], "textured_plate_temp": ["55"]},
        "filament/generic.json": {"name": "Generic PETG @BBL X9", "filament_id": "GFG99",
                                  "compatible_printers": ["Bambu Lab X9 0.4 nozzle"],
                                  "textured_plate_temp": ["0"], "hot_plate_temp": ["70"]},
        "filament/other.json": {"name": "Bambu PLA Basic @BBL Z1", "inherits": "Bambu PLA Basic @base",
                                "compatible_printers": ["Bambu Lab Z1 0.4 nozzle"]},
    }
    for rel, data in files.items():
        os.makedirs(os.path.join(root, os.path.dirname(rel)), exist_ok=True)
        with open(os.path.join(root, rel), "w") as f:
            json.dump(data, f)
    return root


class FakePrinter:
    config = {"host": "192.168.1.50", "code": "abcd1234", "serial": "X9TEST", "name": ""}
    name = "X9"

    def __init__(self):
        self.started = []
        self.camera = mock.Mock()
        self.camera.snapshot.return_value = b"\xff\xd8plate"

    def start_print(self, remote, slot, md5, name):
        self.started.append((remote, slot, md5, name))
        return True, f"Started {name}."

    def configured(self):
        return True

    def _model(self):
        return "X9"

    def state(self):
        return {"nozzle_diameter": "0.4", "ams": {"ams": [{"id": "0", "tray": [
            {"id": "0", "tray_type": "PETG", "tray_sub_brands": "PETG Basic", "tray_info_idx": "GFG00",
             "tray_color": "FFFFFFFF"},
            {"id": "1", "tray_type": "PLA", "tray_sub_brands": "PLA Basic", "tray_info_idx": "GFA00",
             "tray_color": "000000FF"}]}]}}

    def view(self):
        return {"filament": {"units": [{"id": 0, "name": "AMS", "slots": [
            {"slot": 1, "empty": False, "type": "PETG", "brand": "PETG Basic", "color": "#FFFFFF", "active": False},
            {"slot": 2, "empty": False, "type": "PLA", "brand": "PLA Basic", "color": "#000000", "active": True},
            {"slot": 3, "empty": True, "type": "", "brand": "", "color": "", "active": False}]}]}}


class TestProfiles(unittest.TestCase):
    def setUp(self):
        self.p = Profiles(profile_tree())

    def test_flattened_with_everything_inherited(self):
        m = self.p.flat("machine", "Bambu Lab X9 0.4 nozzle")
        self.assertEqual(m["printable_area"], ["0x0", "250x250"])
        self.assertNotIn("inherits", m)

    def test_print_profile_by_quality(self):
        self.assertEqual(self.p.process("Bambu Lab X9 0.4 nozzle", "X9", "standard"), "0.20mm Standard @BBL X9")
        self.assertEqual(self.p.process("Bambu Lab X9 0.4 nozzle", "X9", "fine"), "0.12mm High Quality @BBL X9")
        self.assertEqual(self.p.process("Bambu Lab X9 0.4 nozzle", "X9", "draft"), "0.20mm Standard @BBL X9")

    def test_filament_by_the_spools_id_for_this_printer_else_generic(self):
        self.assertEqual(self.p.filament("Bambu Lab X9 0.4 nozzle", "GFA00", "PLA"), "Bambu PLA Basic @BBL X9")
        self.assertEqual(self.p.filament("Bambu Lab X9 0.4 nozzle", "GFG00", "PETG"), "Generic PETG @BBL X9")
        self.assertIsNone(self.p.filament("Bambu Lab X9 0.4 nozzle", "GFX00", "TPU"))

    def test_plate_the_filament_can_use(self):
        self.assertEqual(plate_for({"textured_plate_temp": ["55"]}), "Textured PEI Plate")
        self.assertEqual(plate_for({"textured_plate_temp": ["0"], "hot_plate_temp": ["70"]}), "High Temp Plate")


class TestPicture(unittest.TestCase):
    def test_mesh_is_placed_where_the_build_item_puts_it(self):
        path = os.path.join(tempfile.mkdtemp(), "c.3mf")
        cube_3mf(path)
        tris = read_3mf_mesh(path)
        self.assertEqual(tris.shape, (12, 3, 3))
        pts = tris.reshape(-1, 3)
        np.testing.assert_allclose(pts.min(0), [90, 110, 0])
        np.testing.assert_allclose(pts.max(0), [110, 130, 20])

    def test_preview_draws_the_part_on_a_clear_background(self):
        path = os.path.join(tempfile.mkdtemp(), "c.3mf")
        cube_3mf(path)
        img = render_preview(read_3mf_mesh(path), "#FF6A13", size=128)
        self.assertEqual(img.shape, (128, 128, 4))
        self.assertEqual(img[0, 0, 3], 0)
        self.assertGreater((img[:, :, 3] == 255).sum(), 128 * 128 * 0.2)
        self.assertIsNone(render_preview(None))

    def test_plate_picture_goes_into_the_print_file(self):
        path = os.path.join(tempfile.mkdtemp(), "c.3mf")
        cube_3mf(path)
        add_plate_picture(path, b"PNG1")
        add_plate_picture(path, b"PNG2")
        with zipfile.ZipFile(path) as z:
            self.assertEqual(z.read("Metadata/plate_1.png"), b"PNG2")
            self.assertEqual(z.namelist().count("Metadata/plate_1.png"), 1)
            self.assertEqual(z.read("Metadata/plate_1.gcode"), b"; gcode")


class TestJobs(unittest.TestCase):
    def setUp(self):
        self.root = profile_tree()
        self.dir = tempfile.mkdtemp()
        self.sent = []
        self.s = Slicer(self.dir, FakePrinter(), find=lambda: (["fake-studio"], self.root),
                        send=lambda host, code, local, remote: self.sent.append((host, remote)) or (True, ""))
        self.calls = []
        self.s._run = self.fake_run

    def fake_run(self, args, **kw):
        self.calls.append(args)
        out = args[args.index("--outputdir") + 1]
        target = args[args.index("--export-3mf") + 1]
        cube_3mf(os.path.join(out, target))
        with open(os.path.join(out, "result.json"), "w") as f:
            json.dump({"return_code": 0, "sliced_plates": [{"total_predication": 3600 * 1.25, "filaments": [
                {"total_used_g": 12.34}], "objects": [{"bbox": {"width": 20, "depth": 20, "height": 20}}]}]}, f)
        return mock.Mock(returncode=0, stderr="")

    def test_slice_and_send(self):
        ok, job_id = self.s.new_job(b"solid x", "My bracket v2!.stl")
        self.assertTrue(ok)
        self.s.slice(job_id, "fine", True, "0-1", wait=True)
        job = self.s.job(job_id)
        self.assertEqual(job["state"], "ready", job["message"])
        r = job["result"]
        self.assertEqual((r["minutes"], r["grams"], r["filament"], r["colour"]), (75, 12.3, "PLA Basic", "black"))
        self.assertEqual(r["file"], "My_bracket_v2.gcode.3mf")
        self.assertEqual(r["plate"], "Textured PEI Plate")
        self.assertIn("1 hour 15 minutes", describe(r))
        folder = os.path.join(self.dir, "printer3d", "jobs", job_id)
        with open(os.path.join(folder, "process.json")) as f:
            process = json.load(f)
        self.assertEqual((process["layer_height"], process["enable_support"], process["curr_bed_type"]),
                         ("0.12", "1", "Textured PEI Plate"))
        self.assertIsNotNone(self.s.preview_path(job_id))
        self.assertTrue(self.s.preview_jpeg(job_id).startswith(b"\xff\xd8"))
        with zipfile.ZipFile(r["path"]) as z:
            self.assertIn("Metadata/plate_1.png", z.namelist())
        self.assertEqual(self.calls[0][:2], ["nice", "-n"])
        ok, message = self.s.send(job_id)
        self.assertTrue(ok)
        self.assertIn("on the printer as My_bracket_v2.gcode.3mf", message)
        self.assertEqual(self.sent, [("192.168.1.50", "My_bracket_v2.gcode.3mf")])
        self.assertIsNotNone(self.s.job(job_id)["sent"])

    def test_paths_handed_to_bambu_studio_work_from_its_folder(self):
        here = os.getcwd()
        os.chdir(os.path.dirname(self.dir))
        try:
            s = Slicer(os.path.basename(self.dir), FakePrinter(), find=lambda: (["fake-studio"], self.root))
            s._run = self.fake_run
            ok, job_id = s.new_job(b"solid x", "a.stl")
            s.slice(job_id, wait=True)
        finally:
            os.chdir(here)
        args = self.calls[-1]
        self.assertTrue(os.path.isabs(args[-1]) and os.path.isfile(args[-1]))
        self.assertTrue(all(os.path.isabs(p) for p in args[args.index("--load-settings") + 1].split(";")))

    def test_generic_filament_and_its_plate(self):
        ok, job_id = self.s.new_job(b"solid x", "a.stl")
        self.s.slice(job_id, "standard", False, "0-0", wait=True)
        r = self.s.job(job_id)["result"]
        self.assertEqual(r["plate"], "High Temp Plate")  # (this PETG profile says 0 for the textured plate)
        self.assertEqual(r["colour"], "white")

    def test_failed_slice_says_why(self):
        def bad(args, **kw):
            out = args[args.index("--outputdir") + 1]
            with open(os.path.join(out, "result.json"), "w") as f:
                json.dump({"return_code": -100, "error_string": "Nothing to be sliced"}, f)
            return mock.Mock(returncode=1, stderr="")

        self.s._run = bad
        ok, job_id = self.s.new_job(b"solid x", "a.stl")
        self.s.slice(job_id, wait=True)
        job = self.s.job(job_id)
        self.assertEqual(job["state"], "failed")
        self.assertIn("Nothing to be sliced", job["message"])
        self.assertFalse(self.s.send(job_id)[0])

    def test_only_models_are_taken(self):
        self.assertFalse(self.s.new_job(b"%PDF", "letter.pdf")[0])
        self.assertFalse(self.s.new_job(b"", "a.stl")[0])

    def test_options_list_the_loaded_spools(self):
        o = self.s.options()
        self.assertEqual([x["id"] for x in o["slots"]], ["0-0", "0-1"])
        self.assertTrue(o["available"])

    def test_not_installed(self):
        s = Slicer(self.dir, FakePrinter(), find=lambda: ([], None))
        self.assertFalse(s.available()[0])
        self.assertFalse(s.new_job(b"solid", "a.stl")[0])


SLOTS = [{"id": "0-0", "label": "PETG Basic", "color": "#FFFFFF", "type": "PETG"},
         {"id": "0-1", "label": "PLA Basic", "color": "#000000", "type": "PLA"}]


class TestPlainWords(unittest.TestCase):
    def test_settings_said_with_the_file(self):
        r = parse_request("Fuzzy skin, 15% infill, black, 2 copies, add a brim", SLOTS)
        self.assertEqual(r["settings"], {"fuzzy_skin": "external", "sparse_infill_density": "15%",
                                         "brim_type": "outer_only"})
        self.assertEqual((r["copies"], r["slot"]), (2, "0-1"))
        self.assertIn("fuzzy skin", r["said"])

    def test_size_spool_supports(self):
        r = parse_request("in white PETG with supports, 50% bigger", SLOTS)
        self.assertEqual((r["scale"], r["slot"], r["supports"]), (1.5, "0-0", True))
        self.assertEqual(parse_request("half the size")["scale"], 0.5)
        self.assertEqual(parse_request("three copies, no supports")["copies"], 3)
        self.assertFalse(parse_request("three copies, no supports")["supports"])

    def test_stronger_and_quality(self):
        r = parse_request("make it stronger, fine quality")
        self.assertEqual(r["settings"], {"wall_loops": "4", "sparse_infill_density": "35%"})
        self.assertEqual(r["quality"], "fine")
        self.assertEqual(parse_request("quick draft please")["quality"], "draft")
        self.assertEqual(parse_request("ironing for a smooth top")["settings"], {"ironing_type": "top"})
        self.assertIsNone(parse_request("ironing for a smooth top")["quality"])

    def test_a_colour_that_isnt_loaded(self):
        r = parse_request("in red", SLOTS)
        self.assertIsNone(r["slot"])
        self.assertEqual(r["missing"], "red")

    def test_nothing_said(self):
        r = parse_request("", SLOTS)
        self.assertEqual((r["settings"], r["said"], r["scale"], r["copies"]), ({}, [], 1.0, 1))


class TestLibraryAndStart(TestJobs):
    def test_models_are_kept_and_found_by_name(self):
        self.s.new_job(b"solid a", "Shelf_bracket_v2.stl")
        self.s.new_job(b"solid b", "Cable clip.stl")
        self.assertEqual(self.s.find_model("the shelf bracket")["name"], "Shelf_bracket_v2")
        self.assertEqual(self.s.find_model("cable clips")["name"], "Cable clip")
        self.assertIsNone(self.s.find_model("grocery list"))
        self.assertEqual([m["name"] for m in self.s.options()["models"]], ["Cable clip", "Shelf_bracket_v2"])

    def test_words_change_the_slice_and_are_remembered(self):
        ok, job_id = self.s.new_job(b"solid a", "Hook.stl")
        self.s.slice(job_id, "standard", False, "0-0", "fuzzy skin, black, 3 copies, 50% bigger", wait=True)
        args = self.calls[-1]
        self.assertEqual(args.count(args[-1]), 3)  # (the model three times: three copies)
        self.assertEqual(args[args.index("--scale") + 1], "1.5")
        folder = os.path.join(self.dir, "printer3d", "jobs", job_id)
        with open(os.path.join(folder, "process.json")) as f:
            self.assertEqual(json.load(f)["fuzzy_skin"], "external")
        r = self.s.job(job_id)["result"]
        self.assertEqual((r["spool"], r["copies"]), ("0-1", 3))
        self.assertIn("for 3 copies", describe(r))
        self.assertEqual(self.s.find_model("hook")["last"]["words"], "fuzzy skin, black, 3 copies, 50% bigger")

    def test_start_only_after_sending_and_only_once(self):
        ok, job_id = self.s.new_job(b"solid a", "Hook.stl")
        self.s.slice(job_id, wait=True)
        self.assertFalse(self.s.start(job_id)[0])
        self.s.send(job_id)
        ok, message = self.s.start(job_id)
        self.assertTrue(ok, message)
        self.assertEqual(self.s.printer.started[0][0], "Hook.gcode.3mf")
        self.assertFalse(self.s.start(job_id)[0])


class FakeTelegram:
    def __init__(self):
        self.out = []
        self.chat_names = {}

    def __getattr__(self, name):
        return lambda *a, **k: self.out.append((name, a))


class TestPrintChat(TestJobs):
    def setUp(self):
        super().setUp()
        self.tg = FakeTelegram()
        self.said = []
        self.chat = PrintChat(self.s.printer, self.s, self.tg, self.said.append)
        self.s.new_job(b"solid a", "Shelf_bracket_v2.stl")

    def run_threads_inline(self):
        return mock.patch("sentinel.engine.print_chat.threading.Thread",
                          lambda target, args=(), **k: mock.Mock(start=lambda: target(*args)))

    def test_print_again_by_name_with_settings(self):
        understood = self.chat.understood("Print the shelf bracket again in black with fuzzy skin")
        self.assertEqual(understood[0]["name"], "Shelf_bracket_v2")
        self.assertEqual(understood[1], "in black with fuzzy skin")
        self.assertIsNone(self.chat.understood("print my boarding pass"))
        self.assertIsNone(self.chat.understood("what's the shelf bracket"))
        with self.run_threads_inline():
            reply = self.chat.print_by_name(understood, ["42"], spoken=True)
        self.assertIn("tap Start there", reply)
        kinds = [k for k, _ in self.tg.out]
        self.assertIn("send_photo", kinds)  # the part
        start = [a for k, a in self.tg.out if k == "send_photo_with_buttons"]
        self.assertEqual(start[-1][1], b"\xff\xd8plate")  # the plate as it is now, with Start under it
        self.assertTrue(start[-1][3][0][0][1].startswith("p3d:start:"))
        self.assertEqual(self.s.printer.started, [])  # nothing starts until that tap
        self.assertIn("Tap Start on Telegram", self.said[-1])

    def test_start_button(self):
        ok, job_id = self.s.job_from_model(self.s.models()[0]["id"])
        self.s.slice(job_id, wait=True)
        self.s.send(job_id)
        self.assertTrue(self.chat.button("42", 7, f"p3d:start:{job_id}", "cb"))
        self.assertEqual(len(self.s.printer.started), 1)
        self.assertFalse(self.chat.button("42", 7, "cmd:1", "cb"))

    def test_when_the_printer_wont_take_a_start_it_points_to_its_screen(self):
        self.s.printer.can_start = False
        understood = self.chat.understood("print the shelf bracket")
        with self.run_threads_inline():
            reply = self.chat.print_by_name(understood, ["42"], spoken=True)
        self.assertIn("printer's screen", reply)
        self.assertFalse([a for k, a in self.tg.out if k == "send_photo_with_buttons"])  # (no Start button)
        self.assertTrue(any("printer's screen" in str(a) for k, a in self.tg.out if k == "reply_to_chat"))
        self.assertIn("printer's screen", self.said[-1])

    def test_file_with_a_caption(self):
        self.tg.download_file = lambda file_id: b"solid x"
        with self.run_threads_inline():
            self.assertTrue(self.chat.on_file("42", "Hook.stl", "F1", 1000, "fuzzy skin, 2 copies"))
        offer = [a for k, a in self.tg.out if k == "send_photo_with_buttons"][-1]
        self.assertIn("Settings: fuzzy skin, 2 copies", offer[2])
        self.assertTrue(offer[3][0][0][1].startswith("p3d:send:"))
        self.assertFalse(self.chat.on_file("42", "letter.pdf", "F2", 1000))


class TestPrintChatClaude(TestJobs):
    """Claude mode (the default): Sentinel keeps the model and passes the request on; it slices nothing itself."""

    def setUp(self):
        super().setUp()
        self.tg = FakeTelegram()
        self.notes = []
        self.chat = PrintChat(self.s.printer, self.s, self.tg, lambda t: None, to_claude=self.notes.append)
        self.s.new_job(b"solid a", "Shelf_bracket_v2.stl")

    def no_slicing(self):
        return mock.patch.object(self.s, "slice", side_effect=AssertionError("Sentinel sliced"))

    def test_a_file_goes_to_claude_with_its_words(self):
        self.tg.download_file = lambda file_id: b"solid x"
        self.tg.chat_names = {"42": "Sam"}
        with self.no_slicing(), mock.patch("sentinel.engine.print_chat.threading.Thread",
                                           lambda target, args=(), **k: mock.Mock(start=lambda: target(*args))):
            self.assertTrue(self.chat.on_file("42", "Hook.stl", "F1", 1000, "black,\nfuzzy skin"))
        self.assertEqual(len(self.notes), 1)
        note = self.notes[0]
        self.assertIn("Hook.stl", note)
        self.assertIn("from Sam", note)
        self.assertIn('they said: "black,\nfuzzy skin"', note)
        path = note.split("model file: ")[1].split(" |")[0]
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"solid x")  # (kept in the library: "print the hook again" works later)
        self.assertIn("passed it to Claude", self.tg.out[-1][1][1])

    def test_print_again_by_name(self):
        understood = self.chat.understood("print the shelf bracket again in black")
        with self.no_slicing():
            reply = self.chat.print_by_name(understood, ["42"], spoken=True)
        self.assertIn("asked Claude to print Shelf bracket v2", reply)
        self.assertIn('they said: "in black"', self.notes[0])
        self.assertIn("(Jarvis)", self.notes[0])

    def test_a_new_part_is_for_claude_to_design(self):
        understood = self.chat.understood("3D print a hook for the dog leash")
        self.assertEqual(understood, (None, "a hook for the dog leash"))
        reply = self.chat.print_by_name(understood, ["42"], spoken=False)
        self.assertIn("design it", reply)
        self.assertNotIn("model file", self.notes[0])
        self.assertIsNone(self.chat.understood("print my boarding pass"))  # (paper: the DeskJet's, not this)

    def test_setting_sentinel_slices_here_again(self):
        chat = PrintChat(self.s.printer, self.s, self.tg, lambda t: None, to_claude=self.notes.append,
                         use_claude=lambda: False)
        self.assertFalse(chat.claude_mode())
        self.assertIsNone(chat.understood("3D print a hook for the dog leash"))


class TestUpload(unittest.TestCase):
    def test_no_usb_stick_is_explained(self):
        with mock.patch.object(slicer._ImplicitFTPS, "connect"), mock.patch.object(slicer._ImplicitFTPS, "login"), \
                mock.patch.object(slicer._ImplicitFTPS, "prot_p"), \
                mock.patch.object(slicer._ImplicitFTPS, "storbinary",
                                  side_effect=ftplib.error_perm("553 Could not create file.")):
            path = os.path.join(tempfile.mkdtemp(), "x.3mf")
            open(path, "wb").close()
            ok, why = slicer.upload("192.168.1.50", "abcd1234", path, "x.gcode.3mf")
        self.assertFalse(ok)
        self.assertIn("USB stick", why)


class TestWords(unittest.TestCase):
    def test_names(self):
        self.assertEqual(safe_name("../../My Part (v2).STL"), "My Part v2")
        self.assertEqual(safe_name(".stl"), "model")
        self.assertEqual(colour_name("#F5F5F5"), "white")
        self.assertEqual(colour_name("bogus"), "")


if __name__ == "__main__":
    unittest.main()

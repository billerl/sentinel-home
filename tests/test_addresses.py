"""The address book: reading addresses from text and photos, the book itself, and voice questions
(sentinel/engine/addresses.py). Made-up people and places only."""

import _test_env  # noqa: F401  (isolates the event log)

import shutil
import tempfile
import unittest

from sentinel.engine.addresses import (AddressBook, AddressScans, key, label_lines, ocr_lines, one_line, parse_ask,
                                       parse_reply, parse_text)

PASTED = """Grace Miller
12 Oak Street
Apt 2
Springfield, IL 62704
(555) 123-4567

The Smith Family
PO Box 44
Riverton, Ohio 44870-1234
Email: ben@example.com

Kate Jones, 400 W Main St, Suite 5, Lakeview, MI 49001, 555.222.3333
Alex Brown, 9 Elm Rd, Lakeview MI 49001
Liz Green
77 Pine Ave
Dover, DE 19901
Ben Carter
5 Maple Ct
Akron, OH 44301
Merry Christmas!
"""


class TestReadingText(unittest.TestCase):
    def test_blocks_lines_and_run_together(self):
        found = parse_text(PASTED)
        self.assertEqual([c["name"] for c in found],
                         ["Grace Miller", "The Smith Family", "Kate Jones", "Alex Brown", "Liz Green", "Ben Carter"])
        grace, smith, kate = found[0], found[1], found[2]
        self.assertEqual((grace["line1"], grace["line2"], grace["city"], grace["state"], grace["zip"], grace["phone"]),
                         ("12 Oak Street", "Apt 2", "Springfield", "IL", "62704", "(555) 123-4567"))
        self.assertEqual((smith["line1"], smith["state"], smith["zip"], smith["email"]),
                         ("PO Box 44", "OH", "44870-1234", "ben@example.com"))  # (state names become codes)
        self.assertEqual((kate["line1"], kate["line2"], kate["city"], kate["phone"]),
                         ("400 W Main St", "Suite 5", "Lakeview", "555.222.3333"))
        self.assertEqual(found[3]["city"], "Lakeview")  # ("Lakeview MI 49001" without a comma)

    def test_not_addresses(self):
        self.assertEqual(parse_text("Merry Christmas!\nLove, the Millers\n\nSee you soon"), [])
        self.assertEqual(parse_text(""), [])
        # a business card: no address, but a name and a way to reach them
        card = parse_text("Ben Carter\nCarter Plumbing\n555-987-6543")
        self.assertEqual((card[0]["name"], card[0]["phone"]), ("Ben Carter Carter Plumbing", "555-987-6543"))

    def test_ocr_lines_in_reading_order(self):
        boxes = [([[10, 100], [90, 100], [90, 118], [10, 118]], "12 Oak Street", 0.9),
                 ([[10, 78], [90, 78], [90, 96], [10, 96]], "Grace Miller", 0.95),
                 ([[10, 122], [90, 122], [90, 140], [10, 140]], "Springfield, IL 62704", 0.9),
                 ([[10, 300], [90, 300], [90, 318], [10, 318]], "Alex Brown", 0.9),
                 ([[10, 322], [90, 322], [90, 340], [10, 340]], "9 Elm Rd", 0.9),
                 ([[10, 344], [90, 344], [90, 362], [10, 362]], "Lakeview MI 49001", 0.9),
                 ([[10, 400], [90, 400], [90, 418], [10, 418]], "smudge", 0.2)]
        text = ocr_lines(boxes)
        self.assertEqual(text.split("\n")[:4], ["Grace Miller", "12 Oak Street", "Springfield, IL 62704", ""])
        self.assertNotIn("smudge", text)
        self.assertEqual([c["name"] for c in parse_text(text)], ["Grace Miller", "Alex Brown"])
        # OCR's usual slips: spaces dropped, "MI" read as "Ml"
        box = [[0, 0], [9, 0], [9, 18], [0, 18]]
        text = ocr_lines([(box, "AlexBrown", 0.9)])
        self.assertEqual(text, "Alex Brown")
        self.assertEqual(ocr_lines([(box, "12OakStreet", 0.9)]), "12 Oak Street")
        self.assertEqual(ocr_lines([(box, "Ann McDonald", 0.9)]), "Ann McDonald")
        self.assertEqual(parse_text("Alex Brown\n12 Oak Street\nLakeview, Ml 49001")[0]["state"], "MI")

    def test_claude_reply(self):
        reply = ('Here you go: {"contacts": [{"name": "Grace Miller", "line1": "12 Oak St", "city": "Springfield", '
                 '"state": "illinois", "zip": "62704", "country": "USA", "role": "sender"}, '
                 '{"name": "", "line1": ""}, {"name": "Kate Jones", "role": "boss"}, "junk"]}')
        found = parse_reply(reply)
        self.assertEqual([c["name"] for c in found], ["Grace Miller", "Kate Jones"])
        self.assertEqual((found[0]["state"], found[0]["country"], found[0]["role"]), ("IL", "", "sender"))
        self.assertEqual(found[1]["role"], "")
        self.assertIsNone(parse_reply("I can't read that photo."))
        self.assertIsNone(parse_reply(None))

    def test_formats(self):
        c = {"name": "Grace Miller", "line1": "12 Oak St", "line2": "Apt 2", "city": "Springfield", "state": "IL",
             "zip": "62704", "country": ""}
        self.assertEqual(one_line(c), "12 Oak St, Apt 2, Springfield, IL 62704")
        self.assertEqual(label_lines(c), ["Grace Miller", "12 Oak St", "Apt 2", "Springfield, IL 62704"])
        self.assertEqual(key("The Millers"), "miller")
        self.assertEqual(key("Grace & Ben Miller"), "grace ben miller")


class TestAsking(unittest.TestCase):
    def test_questions(self):
        self.assertEqual(parse_ask("What's Grace's address?"), ("Grace", "address"))
        self.assertEqual(parse_ask("what is the address for the Millers"), ("Millers", "address"))
        self.assertEqual(parse_ask("where does Ben live"), ("Ben", "address"))
        self.assertEqual(parse_ask("Hey Jarvis, what's Kate's phone number"), ("Kate", "phone"))
        self.assertEqual(parse_ask("tell me the Smiths' email"), ("Smith", "email"))
        self.assertEqual(parse_ask("what's Liz's contact info"), ("Liz", "all"))

    def test_other_questions(self):
        for said in ("what's my address", "what is the weather", "where is Kate", "what's the wifi password",
                     "what's our address", "turn on the porch light", "what's your name"):
            self.assertIsNone(parse_ask(said), said)


class TestBook(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-addresses-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.book = AddressBook(self.dir)

    def test_add_edit_find_answer_forget(self):
        ok, said = self.book.save({"name": "Grace Miller", "line1": "12 Oak St", "city": "Springfield",
                                   "state": "il", "zip": "62704", "phone": "555-123-4567"}, "Alex")
        self.assertEqual((ok, said), (True, "Added Grace Miller."))
        self.assertFalse(self.book.save({"name": " ", "line1": ""})[0])
        self.assertFalse(self.book.save("nonsense")[0])
        grace = self.book.all()[0]
        self.assertEqual((grace["state"], grace["by"]), ("IL", "Alex"))
        self.assertEqual(self.book.answer("grace"), "Grace Miller: 12 Oak St, Springfield, IL 62704.")
        self.assertEqual(self.book.answer("Grace", "phone"), "Grace Miller: 555-123-4567.")
        self.assertEqual(self.book.answer("Grace", "email"), "Grace Miller: no email saved.")
        self.assertIsNone(self.book.answer("Kate"))
        self.assertEqual([c["name"] for c in self.book.find("the Millers")], ["Grace Miller"])
        ok, _ = self.book.save({"name": "Grace Miller", "line1": "9 Elm Rd", "city": "Lakeview", "state": "MI",
                                "zip": "49001"}, contact_id=grace["id"])
        self.assertTrue(ok)
        self.assertEqual(self.book.all()[0]["phone"], "")  # (the page's edit sends every field)
        self.assertFalse(self.book.save({"name": "X"}, contact_id=999)[0])
        self.assertEqual(self.book.forget(grace["id"]), (True, "Removed."))
        self.assertFalse(self.book.forget(grace["id"])[0])

    def test_keep_updates_people_already_there(self):
        self.book.save({"name": "The Millers", "line1": "12 Oak St", "zip": "62704", "phone": "555-123-4567"})
        old = self.book.all()[0]
        self.assertEqual(self.book.same({"name": "the miller family"})["id"], old["id"])
        self.assertEqual(self.book.same({"name": "G. Miller", "line1": "12  oak st.", "zip": "62704-1111"})["id"], old["id"])
        self.assertIsNone(self.book.same({"name": "Kate Jones", "line1": "1 Other Rd", "zip": "62704"}))
        ok, said = self.book.keep([{"name": "The Miller Family", "line1": "77 Pine Ave", "city": "Dover", "state": "DE",
                                    "zip": "19901", "update": old["id"]},
                                   {"name": "Kate Jones", "line1": "400 W Main St", "update": None}, "junk"], "Ben")
        self.assertEqual((ok, said), (True, "Added 1 and updated 1."))
        millers = self.book.get(old["id"])
        self.assertEqual((millers["name"], millers["line1"], millers["phone"]), ("The Millers", "77 Pine Ave", "555-123-4567"))
        self.assertEqual(len(self.book.all()), 2)
        self.assertEqual(self.book.keep([], "Ben"), (True, "Nothing kept."))

    def test_vcards(self):
        self.book.save({"name": "Grace Miller", "line1": "12 Oak St", "line2": "Apt 2", "city": "Springfield",
                        "state": "IL", "zip": "62704", "phone": "555-123-4567", "note": "met at work; nice"})
        card = self.book.vcards()
        self.assertIn("FN:Grace Miller\r\n", card)
        self.assertIn("ADR;TYPE=HOME:;Apt 2;12 Oak St;Springfield;IL;62704;\r\n", card)
        self.assertIn("NOTE:met at work\\; nice\r\n", card)
        self.assertEqual(AddressBook(tempfile.mkdtemp(dir=self.dir)).vcards(), "")


class TestScans(unittest.TestCase):
    def setUp(self):
        import cv2
        import numpy as np

        self.dir = tempfile.mkdtemp(prefix="sentinel-address-scans-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.book = AddressBook(self.dir)
        self.jpeg = cv2.imencode(".jpg", np.full((2000, 3000, 3), 200, np.uint8))[1].tobytes()
        self.reply = ('{"contacts": [{"name": "Grace Miller", "line1": "12 Oak St", "city": "Springfield", '
                      '"state": "IL", "zip": "62704", "role": "sender"}, {"name": "Alex Brown", "line1": "9 Elm Rd", '
                      '"city": "Lakeview", "state": "MI", "zip": "49001", "role": "recipient"}]}')
        self.claude_on, self.asked, self.read_here = True, [], []

    def scans(self):
        def look(system, prompt, jpeg, what):
            self.asked.append(("look", len(jpeg), what))
            return self.reply

        def complete(system, prompt, what):
            self.asked.append(("text", prompt, what))
            return self.reply

        def here(jpeg):
            self.read_here.append(len(jpeg))
            return "Liz Green\n77 Pine Ave\nDover, DE 19901"
        return AddressScans(self.book, look, complete, lambda: self.claude_on, lambda: "today's limit is used up",
                            read_here=here)

    def test_photo_read_by_claude_then_kept(self):
        self.book.save({"name": "Alex Brown", "line1": "9 Elm Rd", "city": "Lakeview", "state": "MI", "zip": "49001"})
        scans = self.scans()
        self.assertEqual(scans.start(picture=b"not a picture"), (False, "That doesn't look like a photo."))
        ok, sid = scans.start(picture=self.jpeg, by="Kate", wait=True)
        self.assertTrue(ok)
        self.assertEqual(self.asked[0][0], "look")
        self.assertLess(self.asked[0][1], len(self.jpeg) + 1)
        view = scans.view(sid)
        self.assertEqual((view["state"], view["how"], view["photo"]), ("ready", "claude", True))
        grace, alex = view["found"]
        self.assertEqual((grace["role"], grace["update"]), ("sender", None))
        self.assertTrue(alex["unchanged"])  # (already in the book, nothing new: the page leaves it unticked)
        self.assertIsNotNone(scans.photo(sid))
        self.assertEqual(scans.keep(sid, [grace]), (True, "Added 1."))
        self.assertEqual(self.book.find("Grace")[0]["by"], "Kate")
        self.assertIsNone(scans.view(sid))  # (gone once kept, photo too)
        self.assertIsNone(scans.photo(sid))
        self.assertFalse(scans.keep(sid, [grace])[0])

    def test_text_and_reading_here(self):
        scans = self.scans()
        self.assertEqual(scans.start(text="  "), (False, "Paste some addresses first."))
        ok, sid = scans.start(text=PASTED, wait=True)
        self.assertEqual(self.asked[-1][0], "text")
        self.assertEqual(len(scans.view(sid)["found"]), 2)  # (Claude's answer, not the local reading)
        # Claude off: the text is read here
        self.claude_on = False
        ok, sid = self.scans().start(text=PASTED, wait=True)
        view = self.scans().view(sid)  # (a new AddressScans knows nothing of another's scans)
        self.assertIsNone(view)
        scans = self.scans()
        ok, sid = scans.start(text=PASTED, wait=True)
        self.assertEqual((scans.view(sid)["how"], len(scans.view(sid)["found"])), ("here", 6))
        ok, sid = scans.start(picture=self.jpeg, wait=True)
        self.assertEqual([c["name"] for c in scans.view(sid)["found"]], ["Liz Green"])
        self.assertEqual(len(self.read_here), 1)

    def test_claude_failing_falls_back_to_reading_here(self):
        self.reply = None
        scans = self.scans()
        ok, sid = scans.start(picture=self.jpeg, wait=True)
        view = scans.view(sid)
        self.assertEqual((view["state"], view["how"]), ("ready", "here"))
        self.assertIn("today's limit is used up", view["note"])
        self.assertEqual([c["name"] for c in view["found"]], ["Liz Green"])
        scans.cancel(sid)
        self.assertIsNone(scans.view(sid))


if __name__ == "__main__":
    unittest.main()

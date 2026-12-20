"""
The family's address book: who lives where, and how to reach them (the Addresses page).

Addresses come in three ways, and nothing is kept until the person has looked them over and pressed Keep:
  - a photo (an envelope, a Christmas card, a business card, a screenshot): Claude reads it when "ask Claude" is on
    (the household's own subscription, sentinel/engine/assistant.py; the same opt-in as Sortify's drawer photos),
    otherwise RapidOCR reads the text on this PC and parse_text() sorts it into addresses;
  - pasted text (an email signature, a list from a spreadsheet, a text message): Claude when it's on, else
    parse_text(), which knows US-style addresses ("Name / 12 Oak St / Springfield, IL 62704", or all on one line);
  - typed in on the page.
A person who is already in the book (same name, or same street and ZIP) is updated rather than added twice.
Photos are not kept: the picture lives in memory only while it waits to be looked over.

Asked by voice or Telegram: "what's Grace's address?", "what's the Millers' phone number?", "where does Ben live?"
(answered only when someone by that name is in the book; anything else passes through to the other questions).
One row per person or household in recorded_videos/addresses.db.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

FIELDS = ("name", "line1", "line2", "city", "state", "zip", "country", "phone", "email", "note")
FIELD_MAX = {"name": 100, "line1": 120, "line2": 120, "city": 60, "state": 30, "zip": 12, "country": 40,
             "phone": 30, "email": 100, "note": 300}
MAX_CONTACTS = 3000
MAX_FOUND = 40  # addresses from one photo or one paste
TEXT_MAX = 20000  # pasted text read at once
PHOTO_MAX_BYTES = 6 * 1024 * 1024
PHOTO_MAX_PX = 1568  # (as much as Claude looks at)
SCAN_KEEP_SECONDS = 2 * 3600

READ_SYSTEM = """You read mailing addresses and contact details for a family's address book. You are given a photo
(an envelope, a Christmas card, a business card, a letter, a label, a screenshot) or some pasted text. Find every
person, family or business whose address or contact details are written there.

Answer with ONLY a JSON object, no other words:
{"contacts": [{"name": "", "line1": "", "line2": "", "city": "", "state": "", "zip": "", "country": "",
  "phone": "", "email": "", "note": "", "role": ""}]}

- "name": as it's written for addressing mail ("The Miller Family", "Grace and Ben Miller", "Acme Plumbing").
- "line1": the street address or PO Box. "line2": apartment, suite, unit, or "c/o ...". "state": the 2-letter code
  for a US state. "country": only when it isn't the United States.
- "role": on an envelope, "sender" for the return address and "recipient" for the one it's mailed to; else "".
- "note": anything else written that's worth keeping with it (a birthday, "new address from June"), else "".
- Copy what is written. Fix only obvious misreadings. Never make up an address, a ZIP code or any part of one;
  leave a field "" when it isn't there.
- If there are no addresses or contact details: {"contacts": []}. At most 40."""

# ------------------------------------------------------------------ words
_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA",
    "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA",
    "rhode island": "RI", "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX",
    "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY", "district of columbia": "DC", "puerto rico": "PR", "guam": "GU",
}
_CODES = set(_STATES.values()) | {"AS", "MP", "VI", "AA", "AE", "AP"}
_STATE_WORDS = "|".join(sorted((re.escape(s) for s in _STATES), key=len, reverse=True))
# "Springfield, IL 62704" / "Springfield IL 62704-1234" / "Springfield, Illinois 62704"
_CSZ = re.compile(rf"^(?P<city>[A-Za-z][A-Za-z .'\-]*?)\s*,?\s+(?P<state>{_STATE_WORDS}|[A-Za-z]{{2}})\.?\s*,?\s+"
                  r"(?P<zip>\d{5}(?:\s*-\s*\d{4})?)$", re.I)
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_LABEL = re.compile(r"^(?:name|address|addr|street|mailing address|home|phone|tel|telephone|cell|mobile|ph|"
                    r"e-?mail|fax)\s*[:.\-]\s*", re.I)
_STREET = re.compile(r"^(?:\d+[A-Za-z]?\b|p\.?\s*o\.?\s*box\b|post office box\b|box\s+\d|r\.?r\.?\s*\d|"
                     r"rural route\b|hc\s*\d|one\b|two\b)", re.I)
_UNIT = re.compile(r"^(?:apt|apartment|suite|ste|unit|#|bldg|building|floor|fl|lot|rm|room|c/o|attn)\b\.?", re.I)
_COUNTRY = re.compile(r"^(?:usa|u\.s\.a\.?|us|u\.s\.|united states(?: of america)?|america)$", re.I)
_COUNTRIES = re.compile(r"^(?:canada|mexico|united kingdom|uk|england|scotland|ireland|germany|france|italy|spain|"
                        r"australia|new zealand|japan|philippines|india|netherlands|sweden|norway|poland)$", re.I)


def _clean(field: str, value: Any) -> str:
    text = re.sub(r"\s+", " ", value if isinstance(value, str) else "").strip(" ,;")
    if field == "state":
        code = _STATES.get(text.lower().rstrip("."))
        text = code or (text.upper().rstrip(".") if len(text.rstrip(".")) == 2 else text)
    if field == "zip":
        text = re.sub(r"\s*-\s*", "-", text)
    if field == "country" and _COUNTRY.match(text):
        text = ""
    return text[:FIELD_MAX[field]]


def clean_contact(raw: Any) -> Optional[Dict[str, str]]:
    """A contact as the page or Claude sent it, checked and trimmed; None when there's nothing to keep."""
    if not isinstance(raw, dict):
        return None
    c = {f: _clean(f, raw.get(f)) for f in FIELDS}
    if not (c["name"] or c["line1"]):
        return None
    if not c["name"]:
        c["name"] = c["line1"]  # (an address with no name: the page asks for one, but don't lose it)
    return c


def key(name: str) -> str:
    """Loose name for matching: "The Millers" = "miller", "Grace & Ben Miller" = "grace ben miller"."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower().replace("'", ""))
    words = [w for w in words if w not in ("the", "and", "family", "mr", "mrs", "ms", "dr", "household")]
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words)


def _street_key(c: Dict[str, str]) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", c.get("line1", "").lower())) + "|" + c.get("zip", "")[:5]


def one_line(c: Dict[str, Any]) -> str:
    """'12 Oak St, Apt 2, Springfield, IL 62704' (what's said or copied)."""
    town = " ".join(x for x in (", ".join(x for x in (c.get("city"), c.get("state")) if x), c.get("zip")) if x)
    return ", ".join(x for x in (c.get("line1"), c.get("line2"), town, c.get("country")) if x)


def label_lines(c: Dict[str, Any]) -> List[str]:
    """The address as it goes on an envelope."""
    town = " ".join(x for x in (", ".join(x for x in (c.get("city"), c.get("state")) if x), c.get("zip")) if x)
    return [x for x in (c.get("name"), c.get("line1"), c.get("line2"), town, (c.get("country") or "").upper()) if x]


# ------------------------------------------------------------------ reading text here (no Claude)
def _split_line(raw: str) -> List[str]:
    """One pasted line that holds a whole address ("Grace Miller, 12 Oak St, Springfield, IL 62704, 555-1234567")
    -> its parts; any other line comes back as it was."""
    if "," not in raw:
        return [raw]
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    tail: List[str] = []
    while parts and (_PHONE.fullmatch(parts[-1]) or _EMAIL.fullmatch(parts[-1]) or _COUNTRY.match(parts[-1])):
        tail.insert(0, parts.pop())
    if len(parts) >= 3 and _CSZ.match(parts[-2] + ", " + parts[-1]) and not _STREET.match(parts[-2]):
        parts[-2:] = [parts[-2] + ", " + parts[-1]]  # (city, ST ZIP)
    elif not (parts and _CSZ.match(parts[-1])):
        return [raw]
    return parts + tail


def parse_text(text: str) -> List[Dict[str, str]]:
    """Addresses in plain text, US style: one per block (blank lines between), or one per line, or run together
    (a new one starts after a "City, ST ZIP" line). Phones and emails are picked out wherever they are."""
    found: List[Dict[str, str]] = []
    cur: Dict[str, Any] = {"lines": [], "csz": None, "phone": "", "email": "", "country": ""}

    def flush() -> None:
        nonlocal cur
        lines, csz = cur["lines"], cur["csz"]
        c = {f: "" for f in FIELDS}
        c.update(phone=cur["phone"], email=cur["email"], country=cur["country"])
        if csz:
            c.update(city=csz.group("city"), state=csz.group("state"), zip=csz.group("zip"))
        street = next((i for i, line in enumerate(lines) if _STREET.match(line) and not _UNIT.match(line)), None)
        if street is None and csz and len(lines) >= 2:
            street = len(lines) - 1  # (a street without a number: "Rural Route Road")
        names = lines if street is None else lines[:street]
        after = [] if street is None else lines[street + 1:]
        units = [line for line in names if _UNIT.match(line)]
        names = [line for line in names if not _UNIT.match(line)]
        c["name"] = " ".join(names)
        if street is not None:
            c["line1"] = lines[street]
        c["line2"] = ", ".join(units + after)
        kept = clean_contact(c)
        # keep an address, or a name with a way to reach them (a business card); not a stray line of text
        if kept and (c["line1"] or csz or ((c["phone"] or c["email"]) and c["name"])) and len(found) < MAX_FOUND:
            found.append(kept)
        cur = {"lines": [], "csz": None, "phone": "", "email": "", "country": ""}

    for raw in (text or "")[:TEXT_MAX].replace("\r", "").split("\n"):
        raw = raw.strip()
        if not raw:
            if cur["lines"] or cur["csz"]:
                flush()
            continue
        for part in _split_line(raw):
            part = _LABEL.sub("", part).strip(" ,;")
            for kind, pattern in (("email", _EMAIL), ("phone", _PHONE)):
                m = pattern.search(part)
                if m:
                    if cur[kind] and cur["csz"]:
                        flush()  # (the next person's)
                    cur[kind] = cur[kind] or m.group(0)
                    part = _LABEL.sub("", (part[:m.start()] + part[m.end():]).strip(" ,;|·-")).strip(" ,;|·-")
            if not part:
                continue
            if _COUNTRY.match(part) or _COUNTRIES.match(part):
                cur["country"] = part
                continue
            csz = _CSZ.match(part)
            if csz and len(csz.group("state")) == 2 and csz.group("state").upper() not in _CODES:
                fixed = csz.group("state").replace("l", "I").replace("1", "I").upper()  # (OCR's "Ml" = MI)
                if fixed in _CODES:
                    csz = _CSZ.match(part[:csz.start("state")] + fixed + part[csz.end("state"):])
            if csz and (csz.group("state").upper() in _CODES or csz.group("state").lower() in _STATES):
                if cur["csz"]:
                    flush()
                cur["csz"] = csz
                continue
            if cur["csz"]:
                flush()  # a line after "City, ST ZIP" starts the next address
            cur["lines"].append(part)
    if cur["lines"] or cur["csz"]:
        flush()
    return found


def ocr_lines(found: Any) -> str:
    """RapidOCR's boxes -> text in reading order, a blank line where there's a big gap (the next address)."""
    rows = []
    for box, text, score in found or []:
        if score < 0.5 or not str(text).strip():
            continue
        ys = [p[1] for p in box]
        text = re.sub(r"(\d)([A-Z][a-z])", r"\1 \2", str(text).strip())  # (OCR drops spaces: "12OakStreet")
        text = re.sub(r"\b([A-Z][a-z]{2,})([A-Z][a-z]{2,})\b", r"\1 \2", text)  # "AlexBrown" (not "McDonald")
        text = re.sub(r"([a-z]{3,})([A-Z][a-z]{2,})\b", r"\1 \2", text)  # "OakStreet"
        rows.append((min(ys), max(ys), min(p[0] for p in box), text))
    rows.sort(key=lambda r: (r[0], r[2]))
    out, last_bottom = [], None
    for top, bottom, _x, text in rows:
        height = max(1.0, bottom - top)
        if last_bottom is not None and top - last_bottom > 1.2 * height:
            out.append("")
        out.append(text)
        last_bottom = bottom if last_bottom is None else max(last_bottom, bottom)
    return "\n".join(out)


_ocr = None
_ocr_lock = threading.Lock()


def read_photo_here(jpeg: bytes) -> str:
    """The text in a photo, read on this PC (RapidOCR, already used for recipe videos)."""
    global _ocr
    import cv2
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return ""
    with _ocr_lock:
        if _ocr is None:
            _ocr = RapidOCR()
        found, _elapsed = _ocr(img)
    return ocr_lines(found)


def parse_reply(reply: Optional[str]) -> Optional[List[Dict[str, str]]]:
    """Claude's answer -> contacts (each with its "role"); None when it isn't one."""
    text = reply or ""
    try:
        data = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("contacts"), list):
        return None
    out = []
    for raw in data["contacts"][:MAX_FOUND]:
        c = clean_contact(raw)
        if c:
            role = raw.get("role") if isinstance(raw.get("role"), str) else ""
            c["role"] = role if role in ("sender", "recipient") else ""
            out.append(c)
    return out


# ------------------------------------------------------------------ asked by voice / Telegram
_ASK_WHAT = r"(?P<what>address|home address|mailing address|street address|phone number|phone|cell number|" \
            r"cell phone number|number|email address|email|e-mail address|e-mail|contact info|contact information)"
_ASK = [
    # "what's Grace's address" / "what is the Millers' phone number" / "tell me Ben's email"
    re.compile(rf"^(?:(?:what(?:'s| is| are)|tell me|give me|read me|say|look up|find|get|do you (?:know|have))\s+)?"
               rf"(?:the\s+)?(?P<name>.+?)(?:'s|s'|’s|s’)\s+{_ASK_WHAT}(?:\s+again)?$"),
    # "what's the address for Grace Miller" / "address of the Millers" / "phone number for Ben"
    re.compile(rf"^(?:(?:what(?:'s| is| are)|tell me|give me|read me|look up|find|get|do you (?:know|have))\s+)?"
               rf"(?:the\s+)?{_ASK_WHAT}\s+(?:for|of)\s+(?:the\s+)?(?P<name>.+?)$"),
    # "where does Grace live" / "where do the Millers live (now)"
    re.compile(r"^where (?:does|do) (?:the\s+)?(?P<name>.+?) live(?: now| these days)?$"),
]
_NOT_NAMES = re.compile(r"^(?:my|our|your|his|her|their|this|that|the|it|its|it's|this place|here|there|me|us|you|"
                        r"home|house|wifi|wi-fi|ip|the house|the home)$")


def parse_ask(text: str) -> Optional[Tuple[str, str]]:
    """'what's Grace's address?' -> ("Grace", "address"); what is address, phone, email or all."""
    said = re.sub(r"[?!.]+$", "", re.sub(r"\s+", " ", (text or "").strip())).strip()
    said = re.sub(r"^(?:hey |ok |okay )?(?:jarvis|jezebel)[, ]+", "", said, flags=re.I)
    said = re.sub(r"^(?:please|can you|could you)\s+", "", said, flags=re.I)
    for pattern in _ASK:
        m = pattern.match(said.lower())
        if not m:
            continue
        name = said[m.start("name"):m.end("name")].strip(" ,")
        if not name or _NOT_NAMES.match(name.lower()) or len(name) > 60:
            return None
        what = m.groupdict().get("what") or "address"
        what = "phone" if re.search(r"phone|cell|number", what) else "email" if "mail" in what else \
            "all" if "contact" in what else "address"
        return name, what
    return None


# ------------------------------------------------------------------ the book
class AddressBook:
    def __init__(self, root: str, clock=time.time) -> None:
        import os
        self.db_path = os.path.join(os.path.abspath(root), "addresses.db")
        self._clock = clock
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS contacts (id INTEGER PRIMARY KEY, "
                         + ", ".join(f"{f} TEXT NOT NULL DEFAULT ''" for f in FIELDS)
                         + ", by TEXT NOT NULL DEFAULT '', updated REAL NOT NULL)")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _row(r: sqlite3.Row) -> Dict[str, Any]:
        return {"id": r["id"], **{f: r[f] for f in FIELDS}, "by": r["by"], "updated": r["updated"]}

    def all(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            return [self._row(r) for r in conn.execute("SELECT * FROM contacts ORDER BY name COLLATE NOCASE")]

    def get(self, contact_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            r = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        return self._row(r) if r else None

    def same(self, c: Dict[str, Any], book: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
        """The entry already in the book for this person: the same name, or the same street and ZIP."""
        book = self.all() if book is None else book
        name, street = key(c.get("name", "")), _street_key(c)
        for e in book:
            if name and key(e["name"]) == name:
                return e
        if c.get("line1") and street != "|":
            for e in book:
                if e["line1"] and _street_key(e) == street:
                    return e
        return None

    def save(self, raw: Any, by: str = "", contact_id: Optional[int] = None) -> Tuple[bool, str]:
        """The page's edit (contact_id: that entry, every field as given) or a new one."""
        c = clean_contact(raw)
        if c is None:
            return False, "Give a name or an address."
        now = self._clock()
        with self._lock, self._connect() as conn:
            if contact_id is not None:
                cur = conn.execute(f"UPDATE contacts SET {', '.join(f + ' = ?' for f in FIELDS)}, by = ?, updated = ? "
                                   "WHERE id = ?", [c[f] for f in FIELDS] + [by[:40], now, contact_id])
                return (True, f"Saved {c['name']}.") if cur.rowcount else (False, "That entry is gone. Reload the page.")
            if conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0] >= MAX_CONTACTS:
                return False, "The address book is full."
            conn.execute(f"INSERT INTO contacts ({', '.join(FIELDS)}, by, updated) VALUES "
                         f"({', '.join('?' * len(FIELDS))}, ?, ?)", [c[f] for f in FIELDS] + [by[:40], now])
        return True, f"Added {c['name']}."

    def keep(self, entries: Any, by: str = "") -> Tuple[bool, str]:
        """Entries from a photo or a paste, after the person looked them over: someone already in the book is
        updated (the fields given replace theirs; empty ones leave theirs alone), anyone else is added."""
        added, updated = 0, 0
        for raw in (entries if isinstance(entries, list) else [])[:MAX_FOUND]:
            c = clean_contact(raw)
            if c is None:
                continue
            old = None
            if isinstance(raw, dict) and isinstance(raw.get("update"), int):
                old = self.get(raw["update"])
            if old is not None:
                merged = {f: c[f] or old[f] for f in FIELDS}
                merged["name"] = old["name"] if key(old["name"]) == key(c["name"]) else c["name"]
                if self.save(merged, by, contact_id=old["id"])[0]:
                    updated += 1
            elif self.save(c, by)[0]:
                added += 1
        if not added and not updated:
            return True, "Nothing kept."
        said = [f"added {added}" if added else "", f"updated {updated}" if updated else ""]
        return True, (" and ".join(s for s in said if s) + ".").capitalize()

    def forget(self, contact_id: int) -> Tuple[bool, str]:
        with self._lock, self._connect() as conn:
            gone = conn.execute("DELETE FROM contacts WHERE id = ?", (contact_id,)).rowcount
        return (True, "Removed.") if gone else (False, "That entry is already gone.")

    def find(self, name: str) -> List[Dict[str, Any]]:
        """Everyone whose name holds all the words asked: "Grace" finds "Grace Miller", "the Millers" too."""
        words = key(name).split()
        if not words:
            return []
        out = []
        for e in self.all():
            have = key(e["name"]).split()
            if all(w in have for w in words):
                out.append(e)
        return out

    def answer(self, name: str, what: str = "address", spoken: bool = False) -> Optional[str]:
        """'Grace Miller: 12 Oak St, Springfield, IL 62704.' (None when nobody by that name is in the book)."""
        found = self.find(name)
        if not found:
            return None
        lines = []
        for e in found[:3]:
            parts = []
            if what in ("address", "all"):
                parts.append(one_line(e) or "no address saved")
            if what in ("phone", "all"):
                parts.append((("phone " + e["phone"]) if what == "all" else e["phone"]) if e["phone"]
                             else "no phone number saved")
            if what in ("email", "all"):
                parts.append(e["email"] or "no email saved")
            lines.append(f"{e['name']}: {'; '.join(parts)}.")
        if len(found) > 3:
            lines.append(f"And {len(found) - 3} more on the Addresses page.")
        said = " ".join(lines) if spoken else "\n".join(lines)
        if spoken:  # (Jarvis reads "IL" and "St" better spelled out a little)
            said = re.sub(r"\b(\d{5})-(\d{4})\b", r"\1", said)
        return said

    def vcards(self) -> str:
        """Everyone as vCards, for a phone's contacts app."""
        def esc(text: str) -> str:
            return text.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;").replace("\n", "\\n")
        out = []
        for e in self.all():
            card = ["BEGIN:VCARD", "VERSION:3.0", f"FN:{esc(e['name'])}", f"N:;{esc(e['name'])};;;"]
            if e["line1"] or e["city"] or e["zip"]:
                card.append(f"ADR;TYPE=HOME:;{esc(e['line2'])};{esc(e['line1'])};{esc(e['city'])};"
                            f"{esc(e['state'])};{esc(e['zip'])};{esc(e['country'])}")
            if e["phone"]:
                card.append(f"TEL;TYPE=CELL:{esc(e['phone'])}")
            if e["email"]:
                card.append(f"EMAIL:{esc(e['email'])}")
            if e["note"]:
                card.append(f"NOTE:{esc(e['note'])}")
            card.append("END:VCARD")
            out.append("\r\n".join(card))
        return "\r\n".join(out) + ("\r\n" if out else "")


# ------------------------------------------------------------------ a photo or paste being read
class AddressScans:
    """A photo or pasted text being read, then waiting for the person to look it over. In memory only (the photo
    too) until kept or a couple of hours old."""

    def __init__(self, book: AddressBook, look: Callable[[str, str, bytes, str], Optional[str]],
                 complete: Callable[[str, str, str], Optional[str]], claude_on: Callable[[], bool],
                 why_not: Callable[[], str] = lambda: "", read_here: Callable[[bytes], str] = read_photo_here,
                 clock=time.time) -> None:
        self.book, self._look, self._complete, self._claude_on = book, look, complete, claude_on
        self._why_not, self._read_here, self._clock = why_not, read_here, clock
        self._lock = threading.Lock()
        self._scans: Dict[str, Dict[str, Any]] = {}

    def _tidy(self) -> None:
        now = self._clock()
        with self._lock:
            for sid in [s for s, scan in self._scans.items() if now - scan["at"] > SCAN_KEEP_SECONDS]:
                del self._scans[sid]

    def photo(self, sid: Any) -> Optional[bytes]:
        with self._lock:
            scan = self._scans.get(str(sid or ""))
            return scan["jpeg"] if scan is not None else None

    def start(self, picture: Optional[bytes] = None, text: str = "", by: str = "", wait: bool = False
              ) -> Tuple[bool, str]:
        """Take a photo (or pasted text) in and start reading it -> (True, the scan's id) or (False, why not)."""
        jpeg = None
        if picture is not None:
            from sentinel.engine.recipes import shrink_jpeg
            try:
                jpeg = shrink_jpeg(picture, PHOTO_MAX_PX) if picture and len(picture) <= PHOTO_MAX_BYTES else None
            except (ValueError, ImportError):
                jpeg = None
            if jpeg is None:
                return False, "That doesn't look like a photo."
        else:
            text = str(text or "").strip()[:TEXT_MAX]
            if not text:
                return False, "Paste some addresses first."
        self._tidy()
        sid = secrets.token_hex(8)
        claude = self._claude_on()
        scan = {"id": sid, "state": "reading", "by": by[:40], "at": self._clock(), "jpeg": jpeg,
                "how": "claude" if claude else "here", "found": [], "error": "", "note": ""}
        with self._lock:
            self._scans[sid] = scan

        def work() -> None:
            found, note = None, ""
            if claude:
                if jpeg is not None:
                    reply = self._look(READ_SYSTEM, "Read the addresses in this photo.", jpeg, "address photo")
                else:
                    reply = self._complete(READ_SYSTEM, "Read the addresses in this text:\n\n" + text, "address text")
                found = parse_reply(reply)
                if found is None:
                    why = self._why_not() if reply is None else "its answer couldn't be read"
                    note = f"Claude couldn't read it ({why}), so it was read on this PC instead: check it closely."
            if found is None:
                try:
                    found = parse_text(self._read_here(jpeg) if jpeg is not None else text)
                except Exception as e:  # (OCR missing or a bad picture: say so, don't hang)
                    with self._lock:
                        scan.update(state="failed", error=f"The photo couldn't be read here ({e}).")
                    return
                for c in found:
                    c["role"] = ""
                scan["how"] = "here"
            book = self.book.all()
            for c in found:
                old = self.book.same(c, book)
                c["update"] = old["id"] if old is not None else None
                c["update_name"] = old["name"] if old is not None else ""
                c["unchanged"] = old is not None and all(not c[f] or c[f] == old[f] for f in FIELDS)
            with self._lock:
                scan.update(state="ready", found=found, note=note)

        thread = threading.Thread(target=work, name="address-scan", daemon=True)
        thread.start()
        if wait:
            thread.join()
        return True, sid

    def view(self, sid: Any) -> Optional[Dict[str, Any]]:
        with self._lock:
            scan = self._scans.get(str(sid or ""))
            if scan is None:
                return None
            return {k: scan[k] for k in ("id", "state", "how", "found", "error", "note")} | \
                {"photo": scan["jpeg"] is not None}

    def keep(self, sid: Any, entries: Any) -> Tuple[bool, str]:
        with self._lock:
            scan = self._scans.pop(str(sid or ""), None)
        if scan is None or scan["state"] != "ready":
            return False, "That has timed out. Send it again."
        return self.book.keep(entries, scan["by"])

    def cancel(self, sid: Any) -> None:
        with self._lock:
            self._scans.pop(str(sid or ""), None)

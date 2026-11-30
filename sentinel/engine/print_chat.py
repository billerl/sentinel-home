"""
3D printing from Telegram and Jarvis (sentinel/engine/printer3d.py + slicer.py do the work; this is the conversation).

- A model file sent to the bot, with settings in plain words as its caption ("fuzzy skin, black, 2 copies"): sliced,
  a picture with the time and filament, buttons to send it (or slice it with another spool).
- "Print the shelf bracket again in black with fuzzy skin" (Jarvis or Telegram): a model sent before, found by name in
  the slicer's library, sliced and put on the printer straight away (putting a file there is harmless).
- Starting is always a separate tap under a fresh camera picture of the plate: nothing starts from a voice alone
  (someone may have left a part on the plate).

Claude mode (the default since 2026-11-30, setting printer3d_slicing): Sentinel is the middle man. The model is kept
in the library and the request goes to Claude as a line in claude-notes.md; Claude slices it in Bambu Studio and
sends it from there (the only way a print can start remotely: the printer refuses Sentinel's own start). "3D print
a hook for the leash" with no model behind it goes to Claude too, to design. Setting "sentinel" = the old way above.
"""

from __future__ import annotations

import os
import re
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from sentinel.engine.slicer import MODEL_TYPES, colour_name, describe
from sentinel.logging_utils import app_logger

# "print the shelf bracket (again) (in black with fuzzy skin)", "3D print me another benchy", "print two more hooks"
PRINT_REQUEST = re.compile(r"^(?:hey |ok |okay )?(?:(?:can|could|would) you |please |go ahead and )*"
                           r"(?:3 ?d |three d )?print (?:me |us |out |off )?(?P<rest>.+?)(?: please)?[.!?]*$", re.I)
TELEGRAM_FILE_LIMIT = 20 * 1024 * 1024


class PrintChat:
    def __init__(self, printer: Any, slicer: Any, telegram: Any, speak: Callable[[str], Any],
                 to_claude: Optional[Callable[[str], Any]] = None,
                 use_claude: Optional[Callable[[], bool]] = None) -> None:
        self.printer, self.slicer, self.telegram, self.speak = printer, slicer, telegram, speak
        self.to_claude = to_claude
        self._use_claude = use_claude

    def claude_mode(self) -> bool:
        """Claude slices and prints (Sentinel only passes the request on)."""
        return self.to_claude is not None and (self._use_claude is None or bool(self._use_claude()))

    def hand_to_claude(self, what: str, model_id: str = "", words: str = "", source: str = "", who: str = "") -> str:
        """Pass a print (or design) request to Claude; the words to tell the person."""
        parts = [f"3D PRINT REQUEST ({source}{', from ' + who if who else ''}): {what}"]
        if model_id:
            parts.append(f"model file: {self.slicer.model_file(model_id)}")
        if words:
            parts.append(f'they said: "{words}"')
        parts.append("slice it in Bambu Studio, check it, send it to the printer; reply via claude-reply.txt"
                     if model_id else "design it (SolidCraft), slice in Bambu Studio, send; reply via claude-reply.txt")
        self.to_claude(" | ".join(parts))
        app_logger.log("info", "printer3d_to_claude", component="printer3d", action="handoff", has_model=bool(model_id))
        return "Claude will " + ("slice it and send it to the printer" if model_id else "design it and print it") + \
            ". You'll get the print-started message when it begins."

    # ---- a file sent to the bot
    def on_file(self, chat_id: str, name: str, file_id: str, size: int, caption: str = "") -> bool:
        if os.path.splitext(name)[1].lower() not in MODEL_TYPES:
            return False
        if not self.printer.configured():
            self.telegram.reply_to_chat(chat_id, "🧊 No 3D printer is connected yet (Home > 3D printer).")
            return True
        if not self.claude_mode():
            ok, why = self.slicer.available()
            if not ok:
                self.telegram.reply_to_chat(chat_id, "🧊 " + why)
                return True
        if size > TELEGRAM_FILE_LIMIT:
            self.telegram.reply_to_chat(chat_id, "🧊 Telegram only lets me fetch files up to 20 MB. Open the 3D "
                                                 "printer page and choose it there instead.")
            return True
        if self.claude_mode():
            threading.Thread(target=self._file_to_claude, args=(chat_id, name, file_id, caption or ""),
                             name="print-to-claude", daemon=True).start()
            return True
        self.telegram.reply_to_chat(chat_id, f"🧊 Slicing {name} for the {self.printer.name}…")
        threading.Thread(target=self._from_telegram, args=(chat_id, name, file_id, caption or ""),
                         name="slice-telegram", daemon=True).start()
        return True

    def _from_telegram(self, chat_id: str, name: str, file_id: str, words: str) -> None:
        data = self.telegram.download_file(file_id)
        if not data:
            self.telegram.reply_to_chat(chat_id, "🧊 I couldn't fetch that file from Telegram. Try again?")
            return
        ok, job_id = self.slicer.new_job(data, name, self.telegram.chat_names.get(chat_id, ""))
        if not ok:
            self.telegram.reply_to_chat(chat_id, "🧊 " + job_id)
            return
        self._slice_and_offer([chat_id], job_id, words=words)

    def _file_to_claude(self, chat_id: str, name: str, file_id: str, words: str) -> None:
        data = self.telegram.download_file(file_id)
        if not data:
            self.telegram.reply_to_chat(chat_id, "🧊 I couldn't fetch that file from Telegram. Try again?")
            return
        ok, model_id = self.slicer.keep(data, name)
        if not ok:
            self.telegram.reply_to_chat(chat_id, "🧊 " + model_id)
            return
        said = self.hand_to_claude(name, model_id, words.strip(), "Telegram", self.telegram.chat_names.get(chat_id, ""))
        self.telegram.reply_to_chat(chat_id, f"🧊 Got {name}. I've passed it to Claude. {said}")

    def _slice_and_offer(self, chats: List[str], job_id: str, words: str = "", slot: str = "",
                         quality: Optional[str] = None, supports: Optional[bool] = None) -> None:
        """Slice, then a picture with what it'll take and buttons: send it / another spool / not now."""
        self.slicer.slice(job_id, quality, supports, slot, words, wait=True)
        job = self.slicer.job(job_id) or {}
        result = job.get("result")
        if not result:
            for chat in chats:
                self.telegram.reply_to_chat(chat, "🧊 " + (job.get("message") or "Slicing didn't work."))
            return
        caption = self._caption(job) + "\nSend it to the printer?"
        others = [s for s in self.slicer.options()["slots"] if s["id"] != result.get("spool")][:3]
        buttons = [[("📤 Send to the printer", f"p3d:send:{job_id}")]]
        if others:
            buttons.append([(f"Use {s['label']}" + (f" ({colour_name(s['color'])})" if s["color"] else ""),
                             f"p3d:slot:{job_id}:{s['id']}") for s in others])
        buttons.append([("✖️ Not now", f"p3d:no:{job_id}")])
        jpeg = self.slicer.preview_jpeg(job_id)
        for chat in chats:
            if jpeg:
                self.telegram.send_photo_with_buttons(chat, jpeg, caption, buttons)
            else:
                self.telegram.send_text_with_buttons(chat, caption, buttons)

    def _caption(self, job: Dict[str, Any]) -> str:
        result = job["result"]
        text = f"🧊 {job['name']}: {describe(result)} On the {result['plate']}."
        extras = [s for s in result.get("said") or [] if not re.search(r"\b(?:PLA|PETG|ABS|ASA|TPU|PC|PA)\b", s)]
        if extras:
            text += "\nSettings: " + ", ".join(extras) + "."
        if result.get("missing"):
            text += f"\n(No {result['missing']} spool is loaded, so it's sliced for {result['colour']} {result['filament']}.)"
        if result.get("warning"):
            text += f"\n⚠️ {result['warning']}"
        return text

    # ---- buttons under those messages
    def button(self, chat_id: str, message_id: int, data: str, callback_id: str) -> bool:
        m = re.fullmatch(r"p3d:(send|no|slot|start):([0-9a-f-]{15,30})(?::(\d+-\d+))?", data or "")
        if not m:
            return False
        action, job_id, slot = m.groups()
        self.telegram.edit_buttons(chat_id, message_id, [])
        if action == "no":
            self.telegram.answer_button(callback_id, "OK")
            return True
        if action == "slot":
            self.telegram.answer_button(callback_id, "Slicing again")
            job = self.slicer.job(job_id) or {}
            opts = job.get("options") or {}
            threading.Thread(target=self._slice_and_offer, args=([chat_id], job_id, opts.get("words", ""), slot or "",
                                                                  opts.get("quality"), opts.get("supports")),
                             name="slice-telegram", daemon=True).start()
            return True
        if action == "send":
            self.telegram.answer_button(callback_id, "Sending")
            threading.Thread(target=self._send_and_ask, args=([chat_id], job_id), name="print-send",
                             daemon=True).start()
            return True
        self.telegram.answer_button(callback_id, "Starting")
        ok, message = self.slicer.start(job_id)
        self.telegram.reply_to_chat(chat_id, ("▶️ " if ok else "⚠️ ") + message)
        return True

    def _send_and_ask(self, chats: List[str], job_id: str) -> Tuple[bool, str]:
        """Put the file on the printer, then show the plate as it is now with a Start button."""
        ok, message = self.slicer.send(job_id)
        if not ok:
            for chat in chats:
                self.telegram.send_text_with_buttons(chat, "⚠️ " + message,
                                                     [[("📤 Try again", f"p3d:send:{job_id}")]])
            return False, message
        if not getattr(self.printer, "can_start", True):  # (the printer takes a start only from Bambu's own apps)
            for chat in chats:
                self.telegram.reply_to_chat(chat, "✅ " + message)
            return True, message
        jpeg = self.printer.camera.snapshot(wait=12.0)
        text = f"✅ {message}\nThis is the plate right now: is it clear?"
        buttons = [[("▶️ Start printing", f"p3d:start:{job_id}")], [("✖️ Not now", f"p3d:no:{job_id}")]]
        for chat in chats:
            if jpeg:
                self.telegram.send_photo_with_buttons(chat, jpeg, text, buttons)
            else:
                self.telegram.send_text_with_buttons(chat, text + " (The camera didn't answer: look at the printer.)",
                                                     buttons)
        return True, message

    # ---- "print the shelf bracket again with fuzzy skin"
    def understood(self, text: str) -> Optional[Tuple[Optional[Dict[str, Any]], str]]:
        """(the kept model, the rest in plain words) when the text asks to print one by name; else None."""
        if not self.printer.configured():
            return None
        m = PRINT_REQUEST.match(text.strip())
        if not m:
            return None
        words = m.group("rest").split()
        best, best_score, best_k = None, 0.0, 0
        for k in range(1, len(words) + 1):  # the name is the start; the settings follow ("... in black with ...")
            meta, score = self.slicer.match_model(" ".join(words[:k]))
            if meta is not None and score > best_score:
                best, best_score, best_k = meta, score, k
        if best is None:  # (nothing kept by that name: a "3D print a ..." is a new part for Claude to design)
            if self.claude_mode() and re.search(r"\b(?:3 ?d|three d)\b", text, re.I):
                return None, m.group("rest").strip()
            return None
        rest = " ".join(words[best_k:])
        rest = re.sub(r"^(?:again|one more time|another one)\b\s*", "", rest)
        return best, rest

    def print_by_name(self, understood: Tuple[Optional[Dict[str, Any]], str], chats: List[str], spoken: bool) -> str:
        meta, words = understood
        if self.claude_mode():
            source = "Jarvis" if spoken else "Telegram"
            if meta is None:
                return "I've asked Claude to make that. " + self.hand_to_claude(words, source=source)
            last = meta.get("last") or {}
            said = " ".join(w for w in (words, "" if words else last.get("words") or "") if w)
            return (f"I've asked Claude to print {meta['name'].replace('_', ' ')}. "
                    + self.hand_to_claude(meta["name"], meta["id"], said, source))
        if meta is None:
            return "I don't have a model by that name: send me the file."
        ok, why = self.slicer.available()
        if not ok:
            return why
        ok, job_id = self.slicer.job_from_model(meta["id"])
        if not ok:
            return job_id
        last = meta.get("last") or {}
        threading.Thread(target=self._by_name, args=(chats, job_id, words, last, spoken), name="print-by-name",
                         daemon=True).start()
        how = f" ({words})" if words else (" the same way as last time" if last.get("words") else "")
        if not getattr(self.printer, "can_start", True):
            return (f"Slicing {meta['name'].replace('_', ' ')}{how}. I'll put it on the printer's USB stick: start it "
                    f"on the printer's screen (Files) when the plate's clear.")
        return (f"Slicing {meta['name'].replace('_', ' ')}{how}. I'll put it on the printer and send a picture of the "
                f"plate to Telegram: tap Start there when it's clear.")

    def _by_name(self, chats: List[str], job_id: str, words: str, last: Dict[str, Any], spoken: bool) -> None:
        self.slicer.slice(job_id, last.get("quality"), last.get("supports"), last.get("slot") or "",
                          words or last.get("words") or "", wait=True)
        job = self.slicer.job(job_id) or {}
        if not job.get("result"):
            message = job.get("message") or "Slicing didn't work."
            for chat in chats:
                self.telegram.reply_to_chat(chat, "🧊 " + message)
            if spoken:
                self.speak(message)
            return
        jpeg = self.slicer.preview_jpeg(job_id)
        for chat in chats:
            if jpeg:
                self.telegram.send_photo(chat, jpeg, self._caption(job))
            else:
                self.telegram.reply_to_chat(chat, self._caption(job))
        sent, message = self._send_and_ask(chats, job_id)
        if spoken:
            r = job["result"]
            from sentinel.engine.printer3d import minutes_words

            said = f"{job['name'].replace('_', ' ')} is ready: about {minutes_words(r['minutes'])} and {r['grams']:.0f} grams."
            if not sent:
                said += " But " + message
            elif getattr(self.printer, "can_start", True):
                said += " Tap Start on Telegram when the plate's clear."
            else:
                said += " It's on the printer: start it on the printer's screen."
            self.speak(said)

"""
Telegram notification sender for Sentinel Home.
"""

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from sentinel.logging_utils import app_logger


TELEGRAM_MAX_UPLOAD_BYTES = 49 * 1024 * 1024  # Bot API upload limit is 50 MB
# A send that fails or takes longer than this is logged (2026-11-18: alerts from 4:36-4:49 pm reached the family's
# phones in a burst at 5:10, and nothing here said whether Telegram had been slow or the sends had failed).
SLOW_SEND_SECONDS = 5.0


def _open(request: urllib.request.Request, timeout: float) -> bool:
    """POST to the Bot API: True when Telegram took it. Failures and slow answers go in the event log
    (the method only: the URL holds the bot's token)."""
    method = request.full_url.rsplit("/", 1)[-1].split("?", 1)[0][:40]
    started = time.time()
    error = ""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            ok = 200 <= int(response.status) < 300
            if not ok:
                error = f"HTTP {response.status}"
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
        ok, error = False, (str(getattr(e, "reason", "") or e) or type(e).__name__)[:120]
    took = time.time() - started
    if not ok or took > SLOW_SEND_SECONDS:
        app_logger.log("warning" if not ok else "info", "telegram_send_failed" if not ok else "telegram_send_slow",
                       method=method, seconds=round(took, 1), error_message=error, component="telegram",
                       action="send")
    return ok


class TelegramNotifier:
    """Sends Telegram Bot API alerts with cooldown and recipient pause controls."""

    def __init__(self, settings: Dict[str, Any], listen: bool = True):
        # listen=False: don't take messages until start_listening() (the engine wires its command handlers first;
        # a message read before that got the help text instead of being handled; bug hunt 2026-11-13)
        self._listen_allowed = listen
        self.enabled = False
        self.bot_token = ""
        self.chat_ids: List[str] = []
        self.cooldown_seconds = 10.0
        self.include_video = False
        self.last_alert_time = 0.0
        self.paused_until_by_chat: Dict[str, float] = {}
        self._send_lock = threading.Lock()
        self._listener_thread: Optional[threading.Thread] = None
        self._listener_running = False
        self._update_offset: Optional[int] = None
        self._pending_clip_chat_ids: List[str] = []
        self._pending_remote_commands: List[Tuple[str, Dict[str, bool]]] = []
        self._pending_detailed_status_chat_ids: List[str] = []
        self._pending_access_chat_ids: List[str] = []
        self._pending_video_queries: List[Tuple[str, str]] = []
        self._pending_questions: List[Tuple[str, str]] = []
        # Who last wrote in each chat (their Telegram first name): "what plane is that?" looks over them when away
        self.chat_names: Dict[str, str] = {}
        # Button taps: (chat_id, message_id, data, callback_query_id)
        self._pending_buttons: List[Tuple[str, int, str, str]] = []
        # Extra question check supplied by the engine (knows the family's car/owner names).
        self.question_filter: Optional[Callable[[str], bool]] = None
        # When set and returning True, messages nothing else understood go to the engine (Claude)
        # instead of getting the help text.
        self.assistant_available: Optional[Callable[[], bool]] = None
        self._pending_free_text: List[Tuple[str, str]] = []
        self._pending_reminders: List[Tuple[str, str]] = []  # (chat_id, "Remind ..." / "Reminders" / "Cancel reminder N")
        # Set by the engine: is this about a smart plug/switch it knows ("patio lights on")?
        self.switch_filter: Optional[Callable[[str], bool]] = None
        self._pending_switches: List[Tuple[str, str]] = []
        self._pending_routines: List[Tuple[str, str]] = []  # "Routines", "Routine 2 off", "Routine {json}" (a ✅ tap)
        # Set by the engine: a 📍 pin someone sent (chat_id, lat, lon, venue title) and a check that
        # may claim the next typed message (the pin's name); returns True when it handled the text.
        self.location_handler: Optional[Callable[[str, float, float, str], None]] = None
        # (chat, file name, Telegram's file id, size, caption): a file sent to the bot, like a 3D model to print;
        # True = taken
        self.document_handler: Optional[Callable[[str, str, str, int, str], bool]] = None
        self.photo_handler: Optional[Callable[[str, str, str, str], None]] = None  # (chat, file id, name, caption)
        self.text_interceptor: Optional[Callable[[str, str], bool]] = None
        self.update_settings(settings)

    @staticmethod
    def commands_help_text() -> str:
        return (
            "Sentinel bot commands (case-insensitive):\n\n"
            "Pause / resume:\n"
            "- Pause <minutes> — pause Telegram alerts for this chat\n"
            "- Resume — unpause\n"
            "- Pause the <camera> camera for 2 hours — no alerts from that one camera for a while, for everyone "
            "(Telegram, the house speaker, pages reading alerts out); it keeps recording. An hour if no time is "
            "given. Also: Pause all cameras for 30 minutes\n"
            "- Resume the <camera> camera — its alerts back on now; Which cameras are paused?\n\n"
            "Information:\n"
            "- Status — cameras, recording and Telegram options summary\n"
            "- Access — how to reach Sentinel remotely (web link, Tailscale, Remote Desktop)\n"
            "- Videos <when> — send recorded clips, e.g. Videos last 2 hours, Videos 2pm-4pm people\n"
            "- Ask in plain words — Did anyone come by? Any deliveries today? What happened last night?\n"
            "- Movement inside (Wi-Fi sensors) — Any movement inside today? Anyone in the living room this morning?\n"
            "- Family (phones with OwnTracks) — Where is Elizabeth? Who's home? Is Mom at work? When did Ben get to school? What's Grace's tracker battery at?\n"
            "- Pets with a collar tracker — Where's Grace? The dogs are going out / Keep an eye on Grace (checks often for an hour) / The dogs are in / Recall Grace (her collar beeps) / Grace is lost (everyone gets the live map; her collar reports every 30 s) / We found Grace\n"
            "- Send a 📍 location pin, then a name, to add a place (home, school, the salon)\n"
            "- Help — this message\n\n"
            "Where things are:\n"
            "- My darts are in the garage cabinet / I put the 10 mm socket in the red toolbox — remembered\n"
            "- Where are my darts? / Where did I put the socket? / Forget where my darts are / List my things\n\n"
            "Address book (the Addresses page):\n"
            "- What's Grace's address? / What's the Millers' phone number? / Where does Ben live?\n\n"
            "Reminders (sent here on Telegram):\n"
            "- Remind me Wednesday at 9am about my PT appointment — in plain words (Claude works out the time; tap ✅ to save)\n"
            "- Remind 2026-11-04 09:00 PT appointment — the exact form, saved straight away\n"
            "- Reminders — what's coming up; Cancel reminder <number>\n\n"
            "Every morning (Settings > Telegram): 🌅 a recap of the night with a highlight video. Recap — one now.\n"
            "📦 A photo when a package is left at the door. ⚠️ Severe weather warnings as they're issued.\n\n"
            "Smart plugs and switches (names from the Kasa app):\n"
            "- Patio lights on / Turn off the patio lights — switch one\n"
            "- Are the patio lights on? — check one\n"
            "- TV on / TV off; Put on Netflix / Turn on the TV to Hulu (any app on the TV); TV volume up / down; Mute the TV (for 2 minutes); Pause / Resume the TV; Rewind the TV 30 seconds / Fast forward the TV 2 minutes; What's on the TV?\n"
            "- Sleep 30 / Sleep timer an hour / Turn off the TV in 45 minutes — the TV just goes off then, without a word; Cancel the sleep timer\n"
            "- Put the cameras on the Sentinel TV / Reload the cameras — the live view on a TV\n"
            "- Show me the front door (on the TV) — one camera full screen (the Samsung)\n"
            "- Show me Kate's location / everyone's location — a map on the TV (pictures: Family page)\n"
            "- What plane is that? / Any planes around? — planes near the house (near you, when you're away): airline, type, height, where from and to\n"
            "- Any military planes around? — military aircraft within about 170 miles\n"
            "- Show me the planes (on the TV) — a map of the planes near the house\n"
            "- How's the print going? / Is the 3D printer done? — the 3D printer's progress, with a camera picture\n"
            "- Show the 3D printer on the TV — its camera and progress full screen\n"
            "- Send a 3D model file here (.stl, .3mf, .obj, .step, up to 20 MB), with settings in the caption if you like (fuzzy skin, 20% infill, black, 2 copies, a brim, 50% bigger) — sliced for the 3D printer with a picture, time and filament; Send puts it on the printer, then Start under a picture of the plate\n"
            "- Print the shelf bracket again (in black with fuzzy skin) — a model sent before, by name; Start is tapped on Telegram\n"
            "- Let's play Yahtzee — the family dice game on the TV, with a QR code to join (if its address is set)\n"
            "- Soundbar volume up 3 times / Heater power — a button taught on the Remotes page (BroadLink)\n"            "- (voice) Volume up / Volume 50 (Jarvis's speaker) / Spotify up (the music) / Turn the Jabra down / Speak quieter — Jarvis's own speaker (the Jabra, in percent)\n"
            "- Set the heater to 70 / How warm is it inside? / Stop holding the temperature — the heater thermostat\n\n"
            "Routines (when this happens, do that):\n"
            "- New routine: when the back yard camera sees a person after dark, turn on the patio lights until there's no motion for 2 minutes — in plain words (Claude reads it back; tap ✅ to save)\n"
            "- Routines — list them; Routine 2 off / Routine 2 on; Delete routine 2\n\n"
            "Clip:\n"
            "- Clip — record ~10s per connected camera and upload\n\n"
            "Enable / disable (combine with \"and\" or commas):\n"
            "- Recording — motion-triggered clip capture to disk\n"
            "- Messages — Telegram motion alerts (text / clips per settings)\n"
            "- Clips — attach motion recordings to Telegram (checkbox)\n"
            "- Night bug / Night bug filter — scheduled small-motion filter\n"
            "- Reconnect / Auto reconnect — stream reconnect when dropped\n\n"
            "Examples:\n"
            "- Enable recording and messages\n"
            "- Disable clips\n"
            "- Enable night bug filter"
        )

    @staticmethod
    def _parse_chat_ids(value: str) -> List[str]:
        return [item.strip() for item in value.split(",") if item.strip()]

    def _extract_chat_ids_from_settings(self, settings: Dict[str, Any]) -> List[str]:
        chat_ids_raw = str(settings.get("telegram_chat_ids", "")).strip()
        if chat_ids_raw:
            return self._parse_chat_ids(chat_ids_raw)
        legacy = str(settings.get("telegram_chat_id", "")).strip()
        return [legacy] if legacy else []

    def update_settings(self, settings: Dict[str, Any]) -> None:
        """Update notifier settings at runtime."""
        if "telegram_enabled" in settings:
            self.enabled = bool(settings["telegram_enabled"])
        if "telegram_bot_token" in settings:
            self.bot_token = str(settings["telegram_bot_token"]).strip()
        if (
            "telegram_chat_ids" in settings
            or "telegram_chat_id" in settings
            or not self.chat_ids
        ):
            self.chat_ids = self._extract_chat_ids_from_settings(settings)
        if "telegram_cooldown" in settings:
            self.cooldown_seconds = max(0.0, float(settings["telegram_cooldown"]))
        if "telegram_include_video" in settings:
            self.include_video = bool(settings["telegram_include_video"])
        self._refresh_listener_state()

    def is_configured(self) -> bool:
        """Return True when token and at least one chat ID are present."""
        return bool(self.bot_token and self.chat_ids)

    def _api_url(self, method: str) -> str:
        encoded_token = urllib.parse.quote(self.bot_token, safe="")
        return f"https://api.telegram.org/bot{encoded_token}/{method}"

    @staticmethod
    def _post_json(url: str, payload: Dict[str, Any], timeout: int = 8) -> bool:
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return _open(request, timeout)

    def _send_message_to_chat(self, chat_id: str, message: str) -> bool:
        return self._post_json(
            self._api_url("sendMessage"),
            {
                "chat_id": chat_id,
                "text": message,
                "disable_notification": False,
            },
        )

    def _send_video_to_chat(self, chat_id: str, video_path: str, caption: str) -> bool:
        if not os.path.exists(video_path) or os.path.getsize(video_path) > TELEGRAM_MAX_UPLOAD_BYTES:
            return False
        boundary = f"sentinel-{int(time.time() * 1000)}"
        with open(video_path, "rb") as video_file:
            video_bytes = video_file.read()

        parts: List[bytes] = []
        for name, value in [("chat_id", chat_id), ("caption", caption)]:
            parts.append(f"--{boundary}\r\n".encode("utf-8"))
            parts.append(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
            )
            parts.append(f"{value}\r\n".encode("utf-8"))

        filename = os.path.basename(video_path)
        content_type = "video/mp4" if filename.lower().endswith(".mp4") else "video/x-msvideo"
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(
            (
                f'Content-Disposition: form-data; name="video"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        parts.append(video_bytes)
        parts.append(b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        request = urllib.request.Request(
            self._api_url("sendVideo"),
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        return _open(request, 120)

    def _send_photo_to_chat(self, chat_id: str, jpeg: bytes, caption: str) -> bool:
        boundary = f"sentinel-{int(time.time() * 1000)}"
        parts: List[bytes] = []
        for name, value in [("chat_id", chat_id), ("caption", caption)]:
            parts.append(f"--{boundary}\r\n".encode("utf-8"))
            parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
            parts.append(f"{value}\r\n".encode("utf-8"))
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(
            b'Content-Disposition: form-data; name="photo"; filename="sentinel.jpg"\r\n'
            b"Content-Type: image/jpeg\r\n\r\n"
        )
        parts.append(jpeg)
        parts.append(b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        request = urllib.request.Request(
            self._api_url("sendPhoto"),
            data=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        return _open(request, 20)

    def send_photo_with_buttons(self, chat_id: str, jpeg: bytes, caption: str,
                                buttons: List[List[Tuple[str, str]]]) -> Optional[int]:
        """Send a photo with inline buttons (rows of (label, callback data)); returns its message id."""
        if not self.is_configured():
            return None
        markup = json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]})
        boundary = f"sentinel-{int(time.time() * 1000)}"
        parts: List[bytes] = []
        for name, value in [("chat_id", chat_id), ("caption", caption), ("reply_markup", markup)]:
            parts.append(f"--{boundary}\r\n".encode("utf-8"))
            parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
            parts.append(f"{value}\r\n".encode("utf-8"))
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(b'Content-Disposition: form-data; name="photo"; filename="sentinel.jpg"\r\n'
                     b"Content-Type: image/jpeg\r\n\r\n")
        parts.append(jpeg)
        parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        request = urllib.request.Request(
            self._api_url("sendPhoto"), data=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return int(payload["result"]["message_id"]) if payload.get("ok") else None
        except (urllib.error.URLError, TimeoutError, ValueError, OSError, KeyError, TypeError):
            return None

    def consume_button_presses(self) -> List[Tuple[str, int, str, str]]:
        """Return and clear (chat_id, message_id, data, callback_id) taps on inline buttons."""
        pending, self._pending_buttons = self._pending_buttons, []
        return pending

    def answer_button(self, callback_id: str, text: str = "") -> bool:
        """Acknowledge a tap (stops the button's loading spinner; optional toast)."""
        return self._post_json(self._api_url("answerCallbackQuery"), {"callback_query_id": callback_id, "text": text})

    def edit_caption(self, chat_id: str, message_id: int, caption: str) -> bool:
        """Replace a photo's caption and remove its buttons."""
        return self._post_json(self._api_url("editMessageCaption"),
                               {"chat_id": chat_id, "message_id": message_id, "caption": caption})

    def edit_buttons(self, chat_id: str, message_id: int, buttons: List[List[Tuple[str, str]]]) -> bool:
        """Swap a message's inline buttons (rows of (label, callback data)); [] removes them."""
        return self._post_json(self._api_url("editMessageReplyMarkup"), {
            "chat_id": chat_id, "message_id": message_id,
            "reply_markup": {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]},
        })

    def trigger_photo_alert(self, caption: str, jpeg: bytes,
                            buttons: Optional[List[List[Tuple[str, str]]]] = None,
                            on_sent: Optional[Callable[[str, int], None]] = None) -> bool:
        """Send a snapshot with a caption (and optional inline buttons) to every unpaused chat
        (async). The caller applies its own cooldown; the global text-alert cooldown is not used.
        ``on_sent(chat id, message id)`` for each message with buttons, so it can be edited later."""
        if not self.enabled or not self.is_configured():
            return False

        def _send() -> None:
            now_ts = time.time()
            for chat_id in self.chat_ids:
                if self.is_paused(chat_id, now_ts):
                    continue
                message_id = self.send_photo_with_buttons(chat_id, jpeg, caption, buttons) if buttons else None
                if message_id:
                    if on_sent is not None:
                        on_sent(chat_id, message_id)
                    continue
                if not self._send_photo_to_chat(chat_id, jpeg, caption):
                    self._send_message_to_chat(chat_id, caption)

        threading.Thread(target=_send, daemon=True).start()
        return True

    def is_paused(self, chat_id: str, now_ts: float) -> bool:
        paused_until = self.paused_until_by_chat.get(chat_id, 0.0)
        if paused_until <= now_ts:
            self.paused_until_by_chat.pop(chat_id, None)
            return False
        return True

    def unpaused_chats(self) -> List[str]:
        """The chats that get news Sentinel sends on its own (everyone who hasn't said Pause)."""
        now_ts = time.time()
        return [chat_id for chat_id in self.chat_ids if not self.is_paused(chat_id, now_ts)]

    def _remaining_pause_minutes(self, chat_id: str) -> int:
        now_ts = time.time()
        paused_until = self.paused_until_by_chat.get(chat_id, 0.0)
        if paused_until <= now_ts:
            self.paused_until_by_chat.pop(chat_id, None)
            return 0
        remaining_seconds = int(paused_until - now_ts)
        return max(1, (remaining_seconds + 59) // 60)

    def _send_alert(
        self,
        message: str,
        video_path: Optional[str] = None,
        target_chat_ids: Optional[List[str]] = None,
        force_video: bool = False,
    ) -> bool:
        if not self.enabled or not self.is_configured():
            return False
        sent_any = False
        now_ts = time.time()
        recipients = target_chat_ids if target_chat_ids else self.chat_ids
        for chat_id in recipients:
            if self.is_paused(chat_id, now_ts):
                continue
            use_video = (self.include_video or force_video) and video_path and os.path.exists(video_path)
            if use_video:
                # Single-message flow: send only one video message with caption.
                sent = self._send_video_to_chat(chat_id, video_path, message)
                if not sent:
                    sent = self._send_message_to_chat(chat_id, message)
            else:
                sent = self._send_message_to_chat(chat_id, message)
            sent_any = sent_any or sent
        return sent_any

    def trigger_alert(
        self,
        message: str = "Sentinel: motion detected.",
        video_path: Optional[str] = None,
        target_chat_ids: Optional[List[str]] = None,
        force_video: bool = False,
        bypass_cooldown: bool = False,
    ) -> bool:
        """Send an alert asynchronously if enabled and cooldown elapsed."""
        if not self.enabled or not self.is_configured():
            return False
        if not bypass_cooldown:
            with self._send_lock:
                now = time.time()
                if (now - self.last_alert_time) < self.cooldown_seconds:
                    return False
                self.last_alert_time = now
        thread = threading.Thread(
            target=self._send_alert,
            args=(message, video_path, target_chat_ids, force_video),
            daemon=True,
        )
        thread.start()
        return True

    def send_test_message(self) -> bool:
        """Send a synchronous test message from the UI."""
        if not self.enabled or not self.is_configured():
            return False
        return self._send_alert("Sentinel Telegram test message.")

    def consume_clip_requests(self) -> List[str]:
        """Return and clear chat IDs that requested an on-demand clip."""
        requests = list(dict.fromkeys(self._pending_clip_chat_ids))
        self._pending_clip_chat_ids = []
        return requests

    def consume_remote_feature_commands(self) -> List[Tuple[str, Dict[str, bool]]]:
        """Return and clear (chat_id, feature_changes) from Telegram toggle commands."""
        pending = list(self._pending_remote_commands)
        self._pending_remote_commands = []
        return pending

    # Phrases that ask "how do I get to Sentinel from elsewhere?"
    _ACCESS_PHRASES = {
        "access", "remote", "remote access", "connect", "how do i connect",
        "web", "website", "link", "url", "tailscale", "remote desktop", "rdp",
    }

    @classmethod
    def _is_access_request(cls, text: str) -> bool:
        normalized = re.sub(r"[^a-z ]+", "", text.lower()).strip()
        normalized = re.sub(r"\s+", " ", normalized)
        return normalized in cls._ACCESS_PHRASES

    def consume_video_queries(self) -> List[Tuple[str, str]]:
        """Return and clear (chat_id, text) requests for recorded videos."""
        pending, self._pending_video_queries = self._pending_video_queries, []
        return pending

    def consume_questions(self) -> List[Tuple[str, str]]:
        """Return and clear (chat_id, text) plain-language questions ("did anyone come by?")."""
        pending, self._pending_questions = self._pending_questions, []
        return pending

    def consume_reminder_commands(self) -> List[Tuple[str, str]]:
        """Return and clear (chat_id, text) reminder commands."""
        pending, self._pending_reminders = self._pending_reminders, []
        return pending

    def consume_routine_commands(self) -> List[Tuple[str, str]]:
        """Return and clear (chat_id, text) routine commands."""
        pending, self._pending_routines = self._pending_routines, []
        return pending

    def consume_switch_commands(self) -> List[Tuple[str, str]]:
        """Return and clear (chat_id, text) smart plug/switch commands."""
        pending, self._pending_switches = self._pending_switches, []
        return pending

    def consume_free_text(self) -> List[Tuple[str, str]]:
        """Return and clear (chat_id, text) messages none of the built-in commands understood."""
        pending, self._pending_free_text = self._pending_free_text, []
        return pending

    def send_photo(self, chat_id: str, jpeg: bytes, caption: str) -> bool:
        """Synchronously send one photo (used for question replies)."""
        return self._send_photo_to_chat(chat_id, jpeg, caption)

    def send_video(self, chat_id: str, video_path: str, caption: str) -> bool:
        """Synchronously send one video (used for query replies)."""
        return self._send_video_to_chat(chat_id, video_path, caption)

    def consume_access_requests(self) -> List[str]:
        """Return and clear chat IDs that asked how to access Sentinel remotely."""
        chats = list(dict.fromkeys(self._pending_access_chat_ids))
        self._pending_access_chat_ids = []
        return chats

    def consume_detailed_status_requests(self) -> List[str]:
        """Return and clear chat IDs waiting for a full Status reply."""
        chats = list(dict.fromkeys(self._pending_detailed_status_chat_ids))
        self._pending_detailed_status_chat_ids = []
        return chats

    def reply_to_chat(self, chat_id: str, message: str) -> bool:
        """Send a plain text reply (main thread / worker thread safe enough for Bot API)."""
        if not self.is_configured():
            return False
        return self._send_message_to_chat(chat_id, message)

    def remaining_pause_minutes(self, chat_id: str) -> int:
        """Minutes remaining for Pause for this chat, or 0 if active."""
        return self._remaining_pause_minutes(chat_id)

    def start_listening(self) -> None:
        """Begin taking messages and button taps (once whatever handles them is ready)."""
        self._listen_allowed = True
        self._refresh_listener_state()

    def stop_listening(self) -> None:
        """Stop taking new messages (shutting down: unread ones stay with Telegram for the next start)."""
        self._listen_allowed = False
        self._listener_running = False

    def _refresh_listener_state(self) -> None:
        if self.enabled and self.is_configured() and self._listen_allowed:
            self._start_listener()
        else:
            self._listener_running = False

    def _start_listener(self) -> None:
        # Set first: turned off and on again within one long poll, the old thread is still alive and just carries
        # on (it checks this flag when its poll returns); set after the early return, it read False and quit, and
        # Telegram stopped listening until a restart (bug hunt 2026-11-13)
        self._listener_running = True
        if self._listener_thread and self._listener_thread.is_alive():
            return
        self._listener_thread = threading.Thread(
            target=self._listener_loop,
            daemon=True,
        )
        self._listener_thread.start()

    def _listener_loop(self) -> None:
        while self._listener_running and self.enabled and self.is_configured():
            try:
                self._process_pause_commands()
            except Exception as e:  # keep listening, but say what went wrong
                app_logger.log("error", "telegram_listen_failed", error_message=str(e)[:300], component="telegram",
                               action="listen")
            time.sleep(2)

    def _process_pause_commands(self) -> None:
        params = {"timeout": 20}
        if self._update_offset is not None:
            params["offset"] = self._update_offset
        url = (
            f"{self._api_url('getUpdates')}?{urllib.parse.urlencode(params)}"
        )
        try:
            with urllib.request.urlopen(url, timeout=25) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError):
            return

        if not payload.get("ok"):
            return
        for item in payload.get("result", []):
            update_id = int(item.get("update_id", 0))
            self._update_offset = update_id + 1
            press = item.get("callback_query")
            if press:
                chat_id = str(((press.get("message") or {}).get("chat") or {}).get("id", "")).strip()
                if chat_id and chat_id in self.chat_ids:  # only our own chats may press our buttons
                    self._pending_buttons.append((chat_id, int(press["message"].get("message_id", 0)),
                                                  str(press.get("data", ""))[:64], str(press.get("id", ""))))
                continue
            message = item.get("message", {})
            chat = message.get("chat", {})
            chat_id = str(chat.get("id", "")).strip()
            text = str(message.get("text", "")).strip()
            if not chat_id:
                continue
            if chat_id not in self.chat_ids:
                app_logger.log("warning", "telegram_message_ignored", chat_id=chat_id, chat_type=chat.get("type"),
                               reason="chat not in Telegram chat IDs", component="telegram", action="listen")
                continue
            pin = message.get("location")
            if isinstance(pin, dict) and self.location_handler is not None:
                try:
                    lat, lon = float(pin["latitude"]), float(pin["longitude"])
                except (KeyError, TypeError, ValueError):
                    continue
                title = str((message.get("venue") or {}).get("title") or "")[:40]
                app_logger.log("info", "telegram_location_received", chat_id=chat_id, component="telegram",
                               action="listen")
                self.location_handler(chat_id, lat, lon, title)
                continue
            doc = message.get("document")
            if isinstance(doc, dict) and self.document_handler is not None and doc.get("file_id"):
                name = str(doc.get("file_name") or "")[:200]
                app_logger.log("info", "telegram_file_received", chat_id=chat_id, size=int(doc.get("file_size") or 0),
                               kind=os.path.splitext(name)[1].lower()[:8], component="telegram", action="listen")
                try:
                    taken = self.document_handler(chat_id, name, str(doc["file_id"]), int(doc.get("file_size") or 0),
                                                  str(message.get("caption") or "")[:300])
                except Exception as e:  # (never stop listening over one file)
                    app_logger.log("error", "telegram_file_failed", error_message=str(e)[:300], component="telegram",
                                   action="listen")
                    taken = True
                if taken:
                    continue
                if self.photo_handler is not None and os.path.splitext(name)[1].lower() in (".jpg", ".jpeg", ".png",
                                                                                           ".heic", ".webp"):
                    self._photo(chat_id, message, str(doc["file_id"]), name)  # (sent as a file: full size)
                    continue
            sizes = message.get("photo")
            if isinstance(sizes, list) and sizes and self.photo_handler is not None:
                biggest = max((p for p in sizes if isinstance(p, dict) and p.get("file_id")),
                              key=lambda p: int(p.get("width") or 0) * int(p.get("height") or 0), default=None)
                if biggest is not None:
                    self._photo(chat_id, message, str(biggest["file_id"]), "photo.jpg")
                    continue
            if not text:
                app_logger.log("info", "telegram_message_ignored", chat_id=chat_id,
                               reason="no text (photo, voice or sticker)", component="telegram", action="listen")
                self._send_message_to_chat(chat_id, "I can only read typed messages (and 📍 location pins, to name a "
                                                    "place; photos go to Claude). Send Help for what I can do.")
                continue
            app_logger.log("info", "telegram_message_received", chat_id=chat_id, length=len(text),
                           component="telegram", action="listen")
            sender = message.get("from") if isinstance(message.get("from"), dict) else {}
            self.chat_names[chat_id] = str(sender.get("first_name") or "")[:40]

            self.route_text(chat_id, text)

    @classmethod
    def is_command(cls, text: str) -> bool:
        """Is this exactly one of Sentinel's own commands (what a "Do it" button may run)?"""
        from sentinel.engine.commands import parse_feature_toggle
        from sentinel.engine.queries import is_video_query
        from sentinel.engine.reminders import is_reminder_command
        from sentinel.engine.routines import is_routine_command
        from sentinel.engine.switches import COMMAND as SWITCH_COMMAND

        t = text.strip()
        if re.fullmatch(r"(?i)(resume|status|help|clip|pause\s+\d{1,4})", t) or cls._is_access_request(t) \
                or is_reminder_command(t) or SWITCH_COMMAND.match(t) or is_routine_command(t):
            return True
        changes, err = parse_feature_toggle(t)
        return bool(changes) and err is None or is_video_query(t)

    def route_text(self, chat_id: str, text: str, from_button: bool = False) -> None:
        """Handle one typed message (or a command from a "Do it" button)."""
        if not from_button and self.text_interceptor is not None and self.text_interceptor(chat_id, text):
            return
        if re.match(r"^resume$", text, flags=re.IGNORECASE):
            self.paused_until_by_chat.pop(chat_id, None)
            self._send_message_to_chat(chat_id, "Sentinel notifications resumed.")
            return

        if re.match(r"^status$", text, flags=re.IGNORECASE):
            self._pending_detailed_status_chat_ids.append(chat_id)
            return

        if self._is_access_request(text):
            self._pending_access_chat_ids.append(chat_id)
            return

        from sentinel.engine.reminders import is_reminder_command

        if is_reminder_command(text):
            self._pending_reminders.append((chat_id, text.strip()))
            return

        from sentinel.engine.routines import COMMAND as ROUTINE_JSON, REQUEST as ROUTINE_REQUEST, is_routine_command

        if is_routine_command(text) and (from_button or not ROUTINE_JSON.match(text.strip())):
            self._pending_routines.append((chat_id, text.strip()))  # a routine itself only from a ✅ tap
            return

        if not from_button and ROUTINE_REQUEST.search(text) and self.assistant_available is not None \
                and self.assistant_available():
            self._pending_free_text.append((chat_id, text))  # "new routine: when ..." -> Claude builds it
            return

        if self.switch_filter is not None and self.switch_filter(text):
            self._pending_switches.append((chat_id, text.strip()))
            return

        from sentinel.engine.queries import is_video_query

        if is_video_query(text):
            self._pending_video_queries.append((chat_id, text))
            return

        from sentinel.engine.questions import QUESTION_HELP, is_question

        if is_question(text) or (self.question_filter is not None and self.question_filter(text)):
            self._pending_questions.append((chat_id, text))
            return

        if re.match(r"^help$", text, flags=re.IGNORECASE):
            self._send_message_to_chat(
                chat_id,
                self.commands_help_text(),
            )
            return

        if re.match(r"^clip$", text, flags=re.IGNORECASE):
            self._pending_clip_chat_ids.append(chat_id)
            self._send_message_to_chat(
                chat_id,
                "Sentinel is recording a 10-second clip now.",
            )
            return

        from sentinel.engine.commands import parse_feature_toggle

        changes, parse_err = parse_feature_toggle(text)
        if parse_err is not None:
            if not from_button and self.assistant_available is not None and self.assistant_available():
                self._pending_free_text.append((chat_id, text))  # "enable alerts": let Claude work it out
            else:
                self._send_message_to_chat(chat_id, parse_err)
            return
        if changes is not None:
            if changes:
                self._pending_remote_commands.append((chat_id, changes))
            return

        match = re.match(r"^pause\s+(\d{1,4})$", text, flags=re.IGNORECASE)
        if not match:
            if not from_button and self.assistant_available is not None and self.assistant_available():
                self._pending_free_text.append((chat_id, text))
            elif text.endswith("?"):  # a question we didn't understand: show the kinds we do
                self._send_message_to_chat(chat_id, "Sorry, I didn't catch that. " + QUESTION_HELP
                                           + "\n\nSend Help for all commands.")
            else:
                self._send_message_to_chat(chat_id, self.commands_help_text())
            return
        minutes = max(1, int(match.group(1)))
        self.paused_until_by_chat[chat_id] = time.time() + (minutes * 60)
        self._send_message_to_chat(
            chat_id,
            f"Sentinel notifications paused for {minutes} minutes.",
        )

    def _photo(self, chat_id: str, message: Dict[str, Any], file_id: str, name: str) -> None:
        sender = message.get("from") if isinstance(message.get("from"), dict) else {}
        self.chat_names[chat_id] = str(sender.get("first_name") or "")[:40]
        app_logger.log("info", "telegram_photo_received", chat_id=chat_id, component="telegram", action="listen")
        try:
            self.photo_handler(chat_id, file_id, name, str(message.get("caption") or "")[:300])
        except Exception as e:  # (never stop listening over one photo)
            app_logger.log("error", "telegram_photo_failed", error_message=str(e)[:300], component="telegram",
                           action="listen")

    def download_file(self, file_id: str, max_bytes: int = 20 * 1024 * 1024) -> Optional[bytes]:
        """A file someone sent the bot (the Bot API hands out files up to 20 MB); None if it can't be had."""
        if not self.is_configured():
            return None
        try:
            with urllib.request.urlopen(f"{self._api_url('getFile')}?{urllib.parse.urlencode({'file_id': file_id})}",
                                        timeout=20) as response:
                info = json.loads(response.read().decode("utf-8"))
            path = str((info.get("result") or {}).get("file_path") or "")
            if not info.get("ok") or not path:
                return None
            url = f"https://api.telegram.org/file/bot{urllib.parse.quote(self.bot_token, safe='')}/{urllib.parse.quote(path)}"
            with urllib.request.urlopen(url, timeout=120) as response:
                data = response.read(max_bytes + 1)
            return data if len(data) <= max_bytes else None
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            app_logger.log("warning", "telegram_download_failed", component="telegram", action="download")
            return None

    def send_location(self, chat_id: str, lat: float, lon: float) -> bool:
        """A map pin (Telegram shows a small map; tapping it opens the phone's maps app)."""
        if not self.is_configured():
            return False
        return self._post_json(self._api_url("sendLocation"), {"chat_id": chat_id, "latitude": lat, "longitude": lon})

    def send_text_with_buttons(self, chat_id: str, text: str, buttons: List[List[Tuple[str, str]]]) -> bool:
        """A text message with inline buttons (rows of (label, callback data))."""
        if not self.is_configured():
            return False
        return self._post_json(self._api_url("sendMessage"), {
            "chat_id": chat_id, "text": text,
            "reply_markup": {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]},
        })

    def edit_text(self, chat_id: str, message_id: int, text: str) -> bool:
        """Replace a text message (and remove its buttons)."""
        return self._post_json(self._api_url("editMessageText"),
                               {"chat_id": chat_id, "message_id": message_id, "text": text})

    def cleanup(self) -> None:
        """Stop background listener when app exits."""
        self._listener_running = False

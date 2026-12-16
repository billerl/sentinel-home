"""
Audio alert system for Sentinel Home.
Supports Kokoro (most natural; voice ids "kokoro:<name>"), Piper TTS (fast neural)
and pyttsx3 as the last fallback.
"""

import io
import os
import queue
import re
import time
import wave
import threading
import subprocess
import audioop
from dataclasses import dataclass
from typing import Dict, Any, List, Optional

import numpy as np
import pyttsx3

from sentinel.audio import devices
from sentinel.logging_utils import app_logger
from sentinel.constants import (
    DEFAULT_SPEECH_SPEED,
    DEFAULT_VOLUME,
    MOTION_TIMEOUT,
)


KOKORO_DIR = os.path.join("models", "kokoro")
# A few of Kokoro's voices: (id, label). The family picked Heart after a side-by-side listen (2026-10-27).
KOKORO_VOICES = (("af_heart", "Heart (US woman, most natural)"), ("af_bella", "Bella (US woman)"),
                 ("am_michael", "Michael (US man)"), ("bf_emma", "Emma (British woman)"),
                 ("bm_george", "George (British man)"), ("bm_fable", "Fable (British man)"))
KOKORO_RATE = 24000
# The PC's own sound card (front line-out jack). Named directly: the service has no desktop sound server,
# so ALSA's "default" (PipeWire) fails there with "Host is down". alsa-sentinel.conf shares the jack with
# the Spotify speaker (spotify_player.py); without it, the bare card plays one sound at a time.
ALSA_CONF = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alsa-sentinel.conf")  # see devices.py
SYSTEM_ALSA_CONF = "/usr/share/alsa/alsa.conf"
MUSIC_CONTROL = "Sentinel Music"  # the Spotify speaker's own volume, created by alsa-sentinel.conf
MUSIC_DUCKED = "60%"  # softvol's scale is in dB: 60% is about -20 dB, music well under the voice


def shared_speaker() -> bool:
    return os.path.exists(devices.alsa_conf_path()) and os.path.exists(SYSTEM_ALSA_CONF)


def alsa_env() -> Dict[str, str]:
    """Environment for ALSA programs (aplay, spotifyd) that use the shared speaker devices."""
    env = dict(os.environ)
    if shared_speaker():
        env["ALSA_CONFIG_PATH"] = f"{SYSTEM_ALSA_CONF}:{devices.alsa_conf_path()}"
    return env


def speaker_device() -> str:
    return "sentinel_speaker" if shared_speaker() else f"plughw:CARD={devices.speaker_card()},DEV=0"


def _volume_control(card: str) -> str:
    """The card's main volume: "Master" on the PC's own, "PCM" on a USB speakerphone."""
    try:
        out = subprocess.run(["amixer", "-c", card, "scontrols"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.TimeoutExpired):
        return "Master"
    names = re.findall(r"'([^']+)',0", out)
    return next((n for n in ("Master", "PCM", "Speaker") if n in names), "Master")


def pc_volume() -> Optional[int]:
    """The speaker card's main volume in percent (everything on it: voice, alerts, music)."""
    card = devices.volume_card()
    try:
        out = subprocess.run(["amixer", "-c", card, "sget", _volume_control(card)], capture_output=True, text=True,
                             timeout=3).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"\[(\d+)%\]", out)
    return int(m.group(1)) if m else None


def set_pc_volume(percent: int) -> bool:
    card = devices.volume_card()
    try:
        return subprocess.run(["amixer", "-q", "-c", card, "sset", _volume_control(card), f"{max(0, min(100, int(percent)))}%"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def kokoro_available() -> bool:
    return os.path.exists(os.path.join(KOKORO_DIR, "kokoro-v1.0.onnx")) and \
        os.path.exists(os.path.join(KOKORO_DIR, "voices-v1.0.bin"))


def split_sentences(text: str) -> List[str]:
    """Kokoro is ~2x faster than real time here: speak sentence 1 while sentence 2 is made."""
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return [p for p in parts if p]


@dataclass
class VoiceInfo:
    """Voice info container compatible with pyttsx3 voice objects."""
    id: str
    name: str


class AudioAlertSystem:
    """Handles text-to-speech alerts for motion detection."""

    def __init__(self, settings: Dict[str, Any]):
        self.last_alert_time = 0
        self.piper_voice = None
        self.tts_engine = None
        self.voices: List[VoiceInfo] = []
        self.voice_ids: List[str] = []
        self._tts_thread: Optional[threading.Thread] = None
        self._speech_rate: int = settings.get("speech_speed", DEFAULT_SPEECH_SPEED)
        self._volume: float = settings.get("volume", DEFAULT_VOLUME)
        self._play_lock = threading.Lock()  # one sound at a time: alerts never talk over the voice assistant
        self._busy = False
        # Talking over the voice assistant (barge-in, 2026-12-15): stop_speaking() cuts the sentence being played
        self._cut = threading.Event()
        self._speaking_proc = None
        self.kokoro = None
        self.kokoro_voice = ""
        self._output: str = settings.get("audio_output", "speakers")

        # Try Piper first (neural, natural-sounding); Kokoro on top when one of its voices is chosen
        self._try_init_piper(settings)
        self._add_kokoro_voices()
        if str(settings.get("voice_id") or "").startswith("kokoro:"):
            self._load_kokoro(settings["voice_id"])

        # Fall back to pyttsx3 if no Piper models found
        if not self.piper_voice:
            self._try_init_pyttsx3(settings)

    # ------------------------------------------------------------------
    # Piper TTS
    # ------------------------------------------------------------------

    def _try_init_piper(self, settings: Dict[str, Any]) -> None:
        """Attempt to initialise the Piper TTS engine."""
        try:
            from piper.voice import PiperVoice  # noqa: F401 – verify importable
        except ImportError:
            print("Piper TTS not installed, falling back to pyttsx3")
            return

        model_dir = "models"
        if not os.path.exists(model_dir):
            return

        onnx_files = sorted(f for f in os.listdir(model_dir) if f.endswith(".onnx"))
        if not onnx_files:
            return

        for onnx_file in onnx_files:
            voice_id = onnx_file[:-5]  # strip .onnx
            self.voices.append(VoiceInfo(id=voice_id, name=self._piper_display_name(voice_id)))
            self.voice_ids.append(voice_id)

        selected_id = settings.get("voice_id", self.voice_ids[0])
        if selected_id not in self.voice_ids:
            selected_id = self.voice_ids[0]

        try:
            self._load_piper_model(selected_id)
            print(f"Piper TTS initialised with voice: {selected_id}")
        except Exception as e:
            print(f"Error loading Piper model '{selected_id}': {e}")
            self.piper_voice = None

    # ------------------------------------------------------------------
    # Kokoro (most natural; ~1.7 s to the first word for a two-sentence answer on this PC)
    # ------------------------------------------------------------------

    def _add_kokoro_voices(self) -> None:
        if not kokoro_available():
            return
        for name, label in KOKORO_VOICES:
            self.voices.append(VoiceInfo(id=f"kokoro:{name}", name=f"Kokoro – {label}"))
            self.voice_ids.append(f"kokoro:{name}")

    def _load_kokoro(self, voice_id: str) -> None:
        try:
            if self.kokoro is None:
                import onnxruntime as ort
                from kokoro_onnx import Kokoro

                options = ort.SessionOptions()
                options.intra_op_num_threads = 3  # leave cores for the cameras
                session = ort.InferenceSession(os.path.join(KOKORO_DIR, "kokoro-v1.0.onnx"), options,
                                               providers=["CPUExecutionProvider"])
                self.kokoro = Kokoro.from_session(session, os.path.join(KOKORO_DIR, "voices-v1.0.bin"))
            self.kokoro_voice = voice_id.split(":", 1)[1]
            print(f"Kokoro TTS initialised with voice: {self.kokoro_voice}")
        except Exception as e:  # missing package or files: keep using Piper
            print(f"Kokoro unavailable ({e}); using Piper")
            self.kokoro, self.kokoro_voice = None, ""

    def _kokoro_speed(self) -> float:
        # 220 is this household's setting and sounded right at Kokoro's normal pace
        return max(0.6, min(1.6, float(self._speech_rate) / 220.0))

    def _speak_kokoro(self, text: str, voice: str = "") -> bool:
        """Make each sentence while the previous one plays, into one player (no gaps)."""
        chunks: "queue.Queue" = queue.Queue()
        name = voice.split(":", 1)[1] if voice.startswith("kokoro:") else self.kokoro_voice
        lang = "en-gb" if name.startswith("b") else "en-us"

        def make() -> None:
            try:
                for sentence in split_sentences(text):
                    audio, _rate = self.kokoro.create(sentence, voice=name, speed=self._kokoro_speed(),
                                                      lang=lang)
                    level = max(0.0, min(1.0, float(self._volume)))
                    chunks.put((np.clip(audio * level, -1, 1) * 32767).astype(np.int16).tobytes())
            except Exception as e:
                print(f"Kokoro error: {e}")
                chunks.put(e)
            chunks.put(None)

        cut = self._cut_event()
        cut.clear()
        threading.Thread(target=make, name="kokoro", daemon=True).start()
        first = chunks.get()
        if first is None or isinstance(first, Exception):
            return False
        if cut.is_set():
            return True  # (interrupted before the first word)
        with self._play_lock:
            proc = self._open_raw_player(KOKORO_RATE)
            self._speaking_proc = proc
            try:
                item = first
                while item is not None and not isinstance(item, Exception) and not cut.is_set():
                    proc.stdin.write(item)
                    proc.stdin.flush()
                    item = chunks.get()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                self._speaking_proc = None
                try:
                    if cut.is_set():
                        proc.kill()
                    else:
                        proc.stdin.close()
                    proc.wait(timeout=120)
                except Exception:
                    proc.kill()
        return True

    def _cut_event(self) -> threading.Event:
        if "_cut" not in self.__dict__:
            self._cut = threading.Event()
        return self._cut

    def stop_speaking(self) -> None:
        """Cut the voice assistant off mid-sentence (someone started talking over it)."""
        self._cut_event().set()
        proc = getattr(self, "_speaking_proc", None)
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass

    def _open_raw_player(self, rate: int):
        server = self._remote_desktop_sound() if self._output == "remote" else None
        if server:
            return subprocess.Popen(["paplay", "--raw", "--format=s16le", f"--rate={rate}", "--channels=1"],
                                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    env={"PULSE_SERVER": f"unix:{server}"})
        return subprocess.Popen(["aplay", "-q", "-D", speaker_device(), "-t", "raw", "-f", "S16_LE", "-r", str(rate), "-c", "1", "-"],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=alsa_env())

    def _speak(self, text: str, voice: str = "") -> bool:
        if self.kokoro is not None and self._speak_kokoro(text, voice):
            return True
        if self.piper_voice:
            return self._speak_piper(text)
        return False

    def _load_piper_model(self, voice_id: str) -> None:
        """Load a Piper .onnx model by voice_id."""
        from piper.voice import PiperVoice
        model_path = os.path.join("models", f"{voice_id}.onnx")
        config_path = model_path + ".json"
        config = config_path if os.path.exists(config_path) else None
        self.piper_voice = PiperVoice.load(model_path, config_path=config)

    @staticmethod
    def _piper_display_name(voice_id: str) -> str:
        """
        Convert a Piper model ID to a readable label.
        e.g. en_US-lessac-medium  -> Lessac (US, Medium)
             en_GB-cori-high      -> Cori (GB, High)
        """
        try:
            lang_part, rest = voice_id.split("-", 1)
            region = lang_part.split("_")[1] if "_" in lang_part else ""
            parts = rest.rsplit("-", 1)
            speaker = parts[0].title()
            quality = parts[1].title() if len(parts) > 1 else ""
            label = speaker
            extras = ", ".join(filter(None, [region, quality]))
            if extras:
                label += f" ({extras})"
            return label
        except Exception:
            return voice_id

    # ------------------------------------------------------------------
    # pyttsx3 fallback
    # ------------------------------------------------------------------

    def _try_init_pyttsx3(self, settings: Dict[str, Any]) -> None:
        """Initialise pyttsx3 as a fallback TTS engine."""
        try:
            self.tts_engine = pyttsx3.init()
            raw_voices = self.tts_engine.getProperty("voices")
            self.voices = [
                VoiceInfo(id=v.id, name=getattr(v, "name", str(v.id)))
                for v in raw_voices
            ]
            self.voice_ids = [v.id for v in self.voices]

            self.tts_engine.setProperty("rate", settings.get("speech_speed", DEFAULT_SPEECH_SPEED))
            self.tts_engine.setProperty("volume", settings.get("volume", DEFAULT_VOLUME))

            voice_id = settings.get("voice_id", self.voice_ids[0] if self.voice_ids else None)
            if voice_id and voice_id in self.voice_ids:
                self.tts_engine.setProperty("voice", voice_id)
            elif self.voice_ids:
                self.tts_engine.setProperty("voice", self.voice_ids[0])

            print("pyttsx3 TTS engine initialised successfully")
        except Exception as e:
            print(f"Error initialising pyttsx3: {e}")
            self.tts_engine = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def trigger_alert(self, message: str = "Motion detected!") -> bool:
        """Speak an alert if the cooldown has elapsed."""
        current_time = time.time()
        # (each skip is logged: a visitor at the front door went unheard on 2026-11-14 and nothing said why)
        why = ("another alert just played" if current_time - self.last_alert_time <= MOTION_TIMEOUT
               else "Jarvis was talking with someone" if self.busy
               else "something else was playing" if self._tts_thread and self._tts_thread.is_alive() or self._play_lock.locked()
               else None)
        if why:
            app_logger.log("info", "alert_not_spoken", text=message[:120], why=why, component="audio", action="alert")
            return False

        self.last_alert_time = current_time
        app_logger.log("info", "alert_spoken", text=message[:120], component="audio", action="alert")

        if self.piper_voice or self.kokoro is not None:
            self._tts_thread = threading.Thread(
                target=self._speak,
                args=(message,),
                daemon=True,
            )
            self._tts_thread.start()
            return True

        if self.tts_engine:
            try:
                self.tts_engine.say(message)
                self.tts_engine.runAndWait()
                return True
            except Exception as e:
                print(f"Error triggering alert: {e}")

        return False

    @property
    def busy(self) -> bool:
        """Set by the voice assistant during a conversation: alerts stay quiet and music is turned down."""
        return getattr(self, "_busy", False)

    @busy.setter
    def busy(self, value: bool) -> None:
        if value != self.busy:
            self.duck_music(value)
        self._busy = value

    @staticmethod
    def duck_music(on: bool) -> None:
        """Turn the PC's Spotify speaker down (or back up) so the voice assistant can hear and be heard."""
        try:
            subprocess.run(["amixer", "-q", "-c", devices.music_card(), "sset", MUSIC_CONTROL, MUSIC_DUCKED if on else "100%"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            pass  # no amixer, or the control doesn't exist yet (the Spotify speaker hasn't played)

    def speak(self, text: str, voice: str = "") -> bool:
        """Say something now and return when it's finished (voice assistant replies).

        ``voice`` ("kokoro:bm_george") overrides the main voice for this sentence; Kokoro only."""
        if self.piper_voice or self.kokoro is not None:
            return self._speak(text, voice)
        if self.tts_engine:
            try:
                with self._play_lock:
                    self.tts_engine.say(text)
                    self.tts_engine.runAndWait()
                return True
            except Exception as e:
                print(f"Error speaking: {e}")
        return False

    def synthesize(self, text: str, voice: str = "") -> Optional[bytes]:
        """The spoken reply as a WAV file instead of out of the speaker (the Talk button on a phone), at full
        level: the phone has its own volume. None when no neural voice is set up."""
        try:
            if self.kokoro is not None:
                name = voice.split(":", 1)[1] if voice.startswith("kokoro:") else self.kokoro_voice
                lang = "en-gb" if name.startswith("b") else "en-us"
                parts = [self.kokoro.create(sentence, voice=name, speed=self._kokoro_speed(), lang=lang)[0]
                         for sentence in split_sentences(text)]
                pcm = (np.clip(np.concatenate(parts), -1, 1) * 32767).astype(np.int16).tobytes() if parts else b""
                buf = io.BytesIO()
                with wave.open(buf, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(KOKORO_RATE)
                    w.writeframes(pcm)
                return buf.getvalue()
            if self.piper_voice:
                from piper.config import SynthesisConfig

                buf = io.BytesIO()
                with wave.open(buf, "wb") as w:
                    self.piper_voice.synthesize_wav(text, w, set_wav_format=True, syn_config=SynthesisConfig(
                        length_scale=150.0 / max(self._speech_rate, 1)))
                return buf.getvalue()
        except Exception as e:
            print(f"Speech for the phone failed: {e}")
        return None

    def tone(self, kind: str = "listen") -> None:
        """A short chime: rising = "I'm listening", falling = "never mind", two high notes = "done"."""
        notes = {"listen": (660, 880), "done": (1047, 1319)}.get(kind, (660, 440))
        rate = 22050
        t = np.arange(int(rate * 0.12)) / rate
        fade = np.minimum(1.0, np.minimum(t, t[::-1]) / 0.01)
        wave_ = np.concatenate([np.sin(2 * np.pi * f * t) * fade for f in notes]) * 0.5
        pcm = (wave_ * max(0.0, min(1.0, float(self._volume))) * 32767).astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm.tobytes())
        self._play(buf.getvalue())

    @staticmethod
    def _remote_desktop_sound() -> Optional[str]:
        """The signed-in desktop's sound server (Remote Desktop sends it to the viewer's PC), if any."""
        path = f"/run/user/{os.getuid()}/pulse/native"
        return path if os.path.exists(path) else None

    def _play(self, wav_payload: bytes) -> None:
        with self._play_lock:
            server = self._remote_desktop_sound() if self._output == "remote" else None
            if server:
                try:
                    done = subprocess.run(["paplay"], input=wav_payload, env={"PULSE_SERVER": f"unix:{server}"},
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
                    if done.returncode == 0:
                        return
                except (OSError, subprocess.TimeoutExpired):
                    pass  # nobody connected: fall back to the PC's own speakers
            proc = subprocess.Popen(
                ["aplay", "-q", "-D", speaker_device(), "-"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=alsa_env(),
            )
            proc.communicate(wav_payload, timeout=120)
            if proc.returncode:
                app_logger.log("warning", "audio_play_failed", device=speaker_device(), code=proc.returncode,
                               component="audio", action="play")

    def _speak_piper(self, text: str) -> bool:
        """Synthesise speech with Piper and play it via aplay."""
        try:
            from piper.config import SynthesisConfig
            length_scale = 150.0 / max(self._speech_rate, 1)
            syn_config = SynthesisConfig(length_scale=length_scale)

            wav_buffer = io.BytesIO()
            with wave.open(wav_buffer, "wb") as wav_file:
                # set_wav_format=True lets piper configure nchannels/samplerate/etc.
                self.piper_voice.synthesize_wav(
                    text, wav_file, syn_config=syn_config, set_wav_format=True
                )

            self._play(self._apply_volume_to_wav(wav_buffer.getvalue(), self._volume))
            return True
        except Exception as e:
            print(f"Piper TTS playback error: {e}")
            return False

    def _apply_volume_to_wav(self, wav_bytes: bytes, volume: float) -> bytes:
        """Scale WAV PCM amplitude to honor volume slider for Piper output."""
        volume_scale = max(0.0, min(1.0, float(volume)))
        if volume_scale == 1.0:
            return wav_bytes
        try:
            source = io.BytesIO(wav_bytes)
            target = io.BytesIO()
            with wave.open(source, "rb") as in_wav:
                params = in_wav.getparams()
                raw_frames = in_wav.readframes(in_wav.getnframes())
                scaled_frames = audioop.mul(
                    raw_frames,
                    in_wav.getsampwidth(),
                    volume_scale,
                )
            with wave.open(target, "wb") as out_wav:
                out_wav.setparams(params)
                out_wav.writeframes(scaled_frames)
            return target.getvalue()
        except Exception:
            return wav_bytes

    def update_settings(self, settings: Dict[str, Any]) -> None:
        """Apply updated settings to the active TTS engine."""
        if "speech_speed" in settings:
            self._speech_rate = settings["speech_speed"]
            if self.tts_engine:
                try:
                    self.tts_engine.setProperty("rate", self._speech_rate)
                except Exception:
                    pass

        if "volume" in settings:
            self._volume = settings["volume"]
            if self.tts_engine:
                try:
                    self.tts_engine.setProperty("volume", self._volume)
                except Exception:
                    pass

        if "audio_output" in settings:
            self._output = settings["audio_output"]

        if "voice_id" in settings:
            new_id = settings["voice_id"]
            if str(new_id).startswith("kokoro:") and new_id in self.voice_ids:
                self._load_kokoro(new_id)
            elif self.piper_voice is not None and new_id in self.voice_ids:
                self.kokoro, self.kokoro_voice = None, ""  # back to Piper (frees Kokoro's memory)
                try:
                    self._load_piper_model(new_id)
                    print(f"Switched Piper voice to: {new_id}")
                except Exception as e:
                    print(f"Error switching Piper voice: {e}")
            elif self.tts_engine and new_id in self.voice_ids:
                try:
                    self.tts_engine.setProperty("voice", new_id)
                except Exception:
                    pass

    def cleanup(self) -> None:
        """Clean up TTS resources."""
        if self.tts_engine:
            try:
                self.tts_engine.stop()
                self.tts_engine = None
            except Exception as e:
                print(f"Error cleaning up TTS: {e}")

"""CPU-friendly offline speech-to-text & Bible verse detector."""

from __future__ import annotations

import queue
import re
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import sounddevice as sd

from bible_db import CANONICAL_BOOKS, find_best_quote_match, normalize_book_name

WORD_NUMS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
    "thirteen": "13", "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19", "twenty": "20", "thirty": "30", "forty": "40",
    "fifty": "50", "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90",
}

ALL_BOOK_PATTERNS = sorted(
    {
        *(b.lower() for b in CANONICAL_BOOKS),
        "psalm",
        "revelations",
        "song of songs",
    },
    key=len,
    reverse=True,
)
BOOK_REGEX_PART = "|".join(re.escape(b) for b in ALL_BOOK_PATTERNS)

REF_REGEX = re.compile(
    rf"\b(?P<book>{BOOK_REGEX_PART})\s+"
    rf"(?:chapter\s+)?(?P<chap>\d{{1,3}})\s*"
    rf"(?::|verse\s+|verses\s+|v\s+|\s+)\s*"
    rf"(?P<v1>\d{{1,3}})"
    rf"(?:\s*(?:-|to|through)\s*(?P<v2>\d{{1,3}}))?\b"
)


def normalize_spoken_text(text: str) -> str:
    t = text.lower()
    t = re.sub(r"\bfirst\b|\b1st\b", "1", t)
    t = re.sub(r"\bsecond\b|\b2nd\b", "2", t)
    t = re.sub(r"\bthird\b|\b3rd\b", "3", t)
    for word, num in WORD_NUMS.items():
        t = re.sub(rf"\b{word}\b", num, t)
    t = re.sub(r"\b([2-9]0)\s+([1-9])\b", lambda m: str(int(m.group(1)) + int(m.group(2))), t)
    return t


def extract_spoken_reference(text: str) -> Optional[Tuple[str, int, int, int]]:
    norm = normalize_spoken_text(text)
    match = REF_REGEX.search(norm)
    if not match:
        return None
    book = normalize_book_name(match.group("book"))
    if not book:
        return None
    chap = int(match.group("chap"))
    v1 = int(match.group("v1"))
    v2 = int(match.group("v2") or v1)
    if v2 < v1:
        v2 = v1
    return book, chap, v1, v2


def list_audio_devices() -> List[Dict]:
    devices = sd.query_devices()
    result = []
    for idx, dev in enumerate(devices):
        if dev["max_input_channels"] > 0:
            result.append({"id": idx, "name": dev["name"]})
    return result


def _get_stream_params(device_id: Optional[int]) -> Tuple[int, int]:
    """Return (native_sample_rate, channels) supported by the selected Windows/Linux audio device."""
    try:
        info = sd.query_devices(device_id, "input")
        sr = int(info.get("default_samplerate") or 48000)
        max_ch = int(info.get("max_input_channels") or 1)
        ch = 2 if max_ch >= 2 else 1
        return sr, ch
    except Exception:
        return 48000, 1


def _resample_to_16k(audio: np.ndarray, src_sr: int) -> np.ndarray:
    if src_sr == 16000 or len(audio) == 0:
        return audio.astype(np.float32)
    target_len = int(round(len(audio) * 16000 / src_sr))
    x_old = np.linspace(0.0, 1.0, num=len(audio), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
    return np.interp(x_new, x_old, audio).astype(np.float32)


def _rms_to_percent(chunk: np.ndarray) -> int:
    rms = float(np.sqrt(np.mean(chunk ** 2))) if len(chunk) else 0.0
    if rms <= 0.0001:
        return 0
    return min(100, int((rms ** 0.45) * 180))


def _open_best_input_stream(
    device_id: Optional[int], callback: Callable
) -> Tuple[sd.InputStream, int, int]:
    """Try native device settings first, then common Windows sample-rate/channel fallbacks."""
    native_sr, native_ch = _get_stream_params(device_id)
    attempts = [
        (native_sr, native_ch),
        (native_sr, 1),
        (48000, 2),
        (48000, 1),
        (44100, 2),
        (44100, 1),
        (16000, 1),
    ]
    seen = set()
    last_err = None
    for sr, ch in attempts:
        if (sr, ch) in seen:
            continue
        seen.add((sr, ch))
        try:
            stream = sd.InputStream(
                device=device_id,
                samplerate=sr,
                channels=ch,
                dtype="float32",
                callback=callback,
            )
            stream.start()
            return stream, sr, ch
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Cannot open audio device {device_id}: {last_err}")


class AudioLevelMonitor:
    """Lightweight VU meter stream that runs when AI is idle so the user can verify sound input."""

    def __init__(
        self,
        on_level: Callable[[int], None],
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.on_level = on_level
        self.on_error = on_error
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self, device_id: Optional[int] = None) -> None:
        self.stop()
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, args=(device_id,), daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None

    def _run(self, device_id: Optional[int]) -> None:
        last_emit = 0.0

        def callback(indata, frames, time_info, status):
            nonlocal last_emit
            now = time.time()
            if now - last_emit >= 0.15:
                last_emit = now
                mono = indata.mean(axis=1) if indata.ndim > 1 else indata[:, 0]
                self.on_level(_rms_to_percent(mono))

        stream = None
        try:
            stream, _sr, _ch = _open_best_input_stream(device_id, callback)
            while not self._stop_event.is_set():
                time.sleep(0.1)
        except Exception as exc:
            self.on_level(0)
            if self.on_error:
                self.on_error(f"Audio device error: {exc}")
        finally:
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass


class SpeechVerseListener:
    """Runs faster-whisper in a background thread and emits detected verses."""

    def __init__(
        self,
        on_reference: Callable[[str, int, int, int, str], None],
        on_transcript: Callable[[str], None],
        on_status: Callable[[bool, str], None],
        on_level: Optional[Callable[[int], None]] = None,
    ) -> None:
        self.on_reference = on_reference
        self.on_transcript = on_transcript
        self.on_status = on_status
        self.on_level = on_level

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._model = None
        self._loaded_model_size: Optional[str] = None
        self._model_size = "tiny.en"
        self.quote_detection = True
        self.translation = "KJV"
        self.running = False

    def start(
        self,
        device_id: Optional[int] = None,
        model_size: str = "tiny.en",
        quote_detection: bool = True,
        translation: str = "KJV",
    ) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self._model_size = model_size
        self.quote_detection = quote_detection
        self.translation = translation
        self._thread = threading.Thread(
            target=self._run_loop, args=(device_id,), daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.running = False
        self.on_status(False, "AI listener stopped")

    def _run_loop(self, device_id: Optional[int]) -> None:
        try:
            self.running = True
            self.on_status(True, f"Loading Whisper ({self._model_size})...")
            if self._model is None or self._loaded_model_size != self._model_size:
                from faster_whisper import WhisperModel

                self._model = WhisperModel(
                    self._model_size, device="cpu", compute_type="int8"
                )
                self._loaded_model_size = self._model_size

            audio_q: queue.Queue = queue.Queue()
            last_lvl_emit = 0.0

            def callback(indata, frames, time_info, status):
                nonlocal last_lvl_emit
                if not self._stop_event.is_set():
                    mono = indata.mean(axis=1) if indata.ndim > 1 else indata[:, 0]
                    audio_q.put(mono.copy())
                    now = time.time()
                    if self.on_level and (now - last_lvl_emit >= 0.15):
                        last_lvl_emit = now
                        self.on_level(_rms_to_percent(mono))

            buffer = np.zeros(0, dtype=np.float32)
            last_ref: Optional[Tuple[str, int, int, int]] = None
            last_time = 0.0

            stream, native_sr, _ch = _open_best_input_stream(device_id, callback)
            chunk_seconds = 3.5
            chunk_samples = int(native_sr * chunk_seconds)
            overlap_samples = int(native_sr * 1.0)
            silence_threshold = 0.005
            cooldown_seconds = 10.0

            self.on_status(True, f"Listening live ({native_sr}Hz)...")
            try:
                while not self._stop_event.is_set():
                    try:
                        data = audio_q.get(timeout=0.4)
                    except queue.Empty:
                        continue

                    buffer = np.concatenate([buffer, data])
                    if len(buffer) < chunk_samples:
                        continue

                    chunk_native = buffer[:chunk_samples]
                    buffer = buffer[chunk_samples - overlap_samples :]

                    if float(np.sqrt(np.mean(chunk_native ** 2))) < silence_threshold:
                        continue

                    chunk_16k = _resample_to_16k(chunk_native, native_sr)
                    segments, _ = self._model.transcribe(
                        chunk_16k, language="en", beam_size=1, vad_filter=True
                    )
                    text = " ".join(seg.text for seg in segments).strip()
                    if not text:
                        continue

                    self.on_transcript(text)
                    parsed = extract_spoken_reference(text)
                    if not parsed and self.quote_detection:
                        parsed = find_best_quote_match(text, self.translation)
                    now = time.time()
                    if parsed and (
                        parsed != last_ref or (now - last_time) > cooldown_seconds
                    ):
                        last_ref = parsed
                        last_time = now
                        book, chap, v1, v2 = parsed
                        self.on_reference(book, chap, v1, v2, text)
            finally:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
        except Exception as exc:
            self.on_status(False, f"AI error: {exc}")
        finally:
            self.running = False
            self.on_status(False, "AI listener stopped")

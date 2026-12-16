"""Continuous microphone capture, offline activation, and Russian STT."""
from __future__ import annotations
import json
from difflib import SequenceMatcher
import logging
import math
import os
import re
import sys
import tempfile
import time
import urllib.request
import zipfile
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from threading import Condition, Event
import numpy as np
import sounddevice as sd
import speech_recognition as sr
from openai import APIConnectionError, APIError, APIStatusError, OpenAI
from vosk import KaldiRecognizer, Model, SetLogLevel
from config import (
    APP_DIR, CHANNELS, COMMAND_START_TIMEOUT_SECONDS, FRAME_DURATION_MS, GROQ_API_KEY, INPUT_DEVICE, OFFLINE_STT, MAX_RECORDING_SECONDS, MIN_SPEECH_SECONDS,
    SAMPLE_RATE, SILENCE_DURATION_SECONDS, SILENCE_RMS_THRESHOLD,
    VOSK_MODEL_DIR, VOSK_MODEL_URL, WAKE_WORDS,
    WHISPER_COMPUTE_TYPE, WHISPER_DEVICE, WHISPER_LANGUAGE, WHISPER_MODEL,
)

logger = logging.getLogger("nexus.audio")
WAKE_GRAMMAR = ("нексус", "нэксус", "моксус", "блэксус", "мексус", "[unk]")
WAKE_ALIASES = WAKE_WORDS | set(WAKE_GRAMMAR[:-1]) | {"моксус", "мексус", "лексус", "нексу", "не ксус", "нэксас"}
WAKE_SIMILARITY = 0.72
TARGET_RMS = 0.08
MAX_INPUT_GAIN = 10.0
NORMALIZED_PEAK = 0.95
RING_SECONDS = 1.2
BLOCK_SECONDS = FRAME_DURATION_MS / 1000
GOOGLE_STT_TIMEOUT = 2.0
GROQ_STT_TIMEOUT = 4.0
STT_PEAK = 10 ** (-3 / 20)
GOOGLE_STT_URL = "https://www.google.com/speech-api/v2/recognize"
COMMAND_PROMPT = (
    "Нексус, открой телеграм, хром, ютуб, вс код, проводник, громкость, яркость, заряд батареи, пауза"
)


class SpeechServiceUnavailable(RuntimeError):
    """Online recognition services could not handle the audio."""


def _center_and_measure(audio: np.ndarray) -> tuple[np.ndarray, float]:
    if audio.size == 0:
        return audio, 0.0
    centered = audio - np.mean(audio)
    return centered, float(np.sqrt(np.mean(np.square(centered))))


def _normalize_input(audio: np.ndarray, rms: float, *,
                     gain_limit: float = MAX_INPUT_GAIN) -> tuple[np.ndarray, float]:
    if rms == 0.0:
        return audio, 1.0
    peak = float(np.max(np.abs(audio)))
    gain = min(gain_limit, max(1.0, TARGET_RMS / rms))
    if peak * gain <= 0.7:
        return audio * gain, gain
    amplified = audio * gain
    magnitude = np.abs(amplified)
    # Compress only peaks above the knee, with a smooth approach to the ceiling.
    knee = 0.7
    headroom = NORMALIZED_PEAK - knee
    compressed = knee + headroom * np.tanh((magnitude - knee) / headroom)
    return np.copysign(np.where(magnitude > knee, compressed, magnitude), amplified), gain


def _normalize_for_stt(audio: np.ndarray, speech_rms: float, threshold: float) -> tuple[np.ndarray, float]:
    if not audio.size or speech_rms < threshold:
        return audio, 1.0
    peak = float(np.quantile(np.abs(audio), 0.995))
    if peak == 0.0:
        return audio, 1.0
    gain = STT_PEAK / peak
    amplified = audio * gain
    magnitude = np.abs(amplified)
    knee = STT_PEAK * 0.85
    headroom = STT_PEAK - knee
    limited = knee + headroom * np.tanh((magnitude - knee) / headroom)
    return np.copysign(np.where(magnitude > knee, limited, magnitude), amplified), gain

def ensure_vosk_model(model_dir: Path = VOSK_MODEL_DIR, model_url: str = VOSK_MODEL_URL) -> Path:
    if model_dir.is_dir():
        return model_dir
    if getattr(sys, "frozen", False):
        raise RuntimeError(f"В папке приложения отсутствует модель Vosk: {model_dir}")
    print(f"Не найдена модель активации: {model_dir.name}")
    answer = input("Скачать модель Vosk для офлайн-детекции? [Y/n]: ").strip().lower()
    if answer not in ("", "y", "yes", "д", "да"):
        raise RuntimeError("Для работы ключевого слова требуется модель Vosk.")
    model_dir.parent.mkdir(parents=True, exist_ok=True)
    print("Скачиваю модель Vosk…")
    with tempfile.TemporaryDirectory(prefix="nexus-vosk-") as temp_dir:
        archive = Path(temp_dir) / "vosk-model.zip"
        urllib.request.urlretrieve(model_url, archive)
        with zipfile.ZipFile(archive) as zip_file:
            root = model_dir.parent.resolve()
            for member in zip_file.infolist():
                target = (model_dir.parent / member.filename).resolve()
                if target != root and root not in target.parents:
                    raise RuntimeError("Архив модели содержит небезопасный путь.")
            zip_file.extractall(model_dir.parent)
    if not model_dir.is_dir():
        raise RuntimeError(f"После распаковки не найдена папка модели: {model_dir}")
    return model_dir

class AudioRing:
    """Fixed-size queue indexed by block number, written by PortAudio."""

    def __init__(self) -> None:
        self._blocks: deque[bytes] = deque(maxlen=round(RING_SECONDS / BLOCK_SECONDS))
        self._ready = Condition()
        self._next = 0
        self._paused = False

    @property
    def next(self) -> int:
        with self._ready:
            return self._next

    def push(self, data) -> None:
        with self._ready:
            if self._paused:
                return
            self._blocks.append(bytes(data))
            self._next += 1
            self._ready.notify()

    def pause(self) -> None:
        with self._ready:
            self._paused = True
            self._ready.notify_all()

    def clear(self) -> None:
        with self._ready:
            self._blocks.clear()

    def resume(self) -> None:
        with self._ready:
            self._paused = False

    def read(self, cursor: int, *events: tuple[Event | None, bool]) -> tuple[int, bytes] | None:
        deadline = time.monotonic() + 1.5
        with self._ready:
            while True:
                if self._paused or any(event is not None and event.is_set() == value for event, value in events):
                    return None
                if self._blocks and cursor < self._next:
                    cursor = max(cursor, self._next - len(self._blocks))
                    return cursor, self._blocks[cursor - (self._next - len(self._blocks))]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("Микрофон перестал отдавать аудиоданные.")
                self._ready.wait(min(remaining, 0.06))


def _strip_wake_prefix(text: str) -> str:
    words = list(re.finditer(r"[a-zа-яё]+", text.casefold()))
    if not words:
        return ""
    if len(words) >= 2 and " ".join(word.group() for word in words[:2]) in WAKE_ALIASES:
        return text[words[1].end():].lstrip(" ,.!?:;—-")
    if Listener._contains_wake_word(words[0].group()):
        return text[words[0].end():].lstrip(" ,.!?:;—-")
    return text.strip()


class Listener:
    """Wait for the wake word, then record and transcribe one command."""
    def __init__(self, model_size: str = WHISPER_MODEL, device: str = WHISPER_DEVICE,
                 compute_type: str = WHISPER_COMPUTE_TYPE, language: str = WHISPER_LANGUAGE,
                 status_callback: Callable[[str], None] | None = None,
                 level_callback: Callable[[float], None] | None = None) -> None:
        self.language = language
        self.status_callback = status_callback or (lambda _message: None)
        self.level_callback = level_callback or (lambda _level: None)
        model_path = ensure_vosk_model()
        SetLogLevel(-1)
        original_cwd = Path.cwd()
        try:
            os.chdir(model_path.parent)
            self.wake_model = Model(model_path.name)
        finally:
            os.chdir(original_cwd)
        self.whisper_model = None
        self.whisper_options = (model_size, device, compute_type)
        self.command_noise_floor = 0.0
        self._ring = AudioRing()
        self._audio_start = 0
        self._wake_end = 0
        self._stream_open = False
        self._decoders: dict[str, KaldiRecognizer] = {}
        self.google = sr.Recognizer()
        self.google.operation_timeout = GOOGLE_STT_TIMEOUT
        self.groq = (
            OpenAI(api_key=GROQ_API_KEY, base_url="https://api.groq.com/openai/v1",
                   timeout=5.0, max_retries=0)
            if GROQ_API_KEY and not OFFLINE_STT else None
        )
        missing_words = [word for word in WAKE_GRAMMAR if self.wake_model.vosk_model_find_word(word) < 0]
        self.wake_needs_open_vocab = bool(missing_words)
        if missing_words:
            logger.info("Vosk vocabulary lacks wake variants %r; enabling a second Vosk decoder.", missing_words)
        grammar = list(WAKE_GRAMMAR)
        if self.wake_needs_open_vocab and self.wake_model.vosk_model_find_word("лексус") >= 0:
            grammar.insert(-1, "лексус")
        self.wake_grammar = json.dumps(grammar, ensure_ascii=False)
        self.input_device, self.input_rate = self._resolve_input_device()
        info = sd.query_devices(self.input_device)
        logger.info("Microphone selected: index=%s name=%r rate=%s Hz", self.input_device, info["name"], self.input_rate)

    def _resolve_input_device(self) -> tuple[int, int]:
        devices = sd.query_devices()
        available = []
        for index, info in enumerate(devices):
            if int(info.get("max_input_channels", 0)) > 0:
                available.append((index, info))
                logger.info("Microphone available: index=%s name=%r inputs=%s default_rate=%s", index, info["name"], info["max_input_channels"], info["default_samplerate"])
        if not available:
            raise RuntimeError("PortAudio не обнаружил микрофон. Проверьте устройства ввода и разрешения Windows.")
        preferred = None
        if INPUT_DEVICE:
            if INPUT_DEVICE.isdigit():
                preferred = int(INPUT_DEVICE)
            else:
                preferred = next((i for i, d in available if INPUT_DEVICE.casefold() in d["name"].casefold()), None)
                if preferred is None:
                    logger.error("NEXUS_INPUT_DEVICE=%r не найден.", INPUT_DEVICE)
        try:
            default = sd.default.device[0]
        except Exception:
            default = None
        candidates = []
        for index in (preferred, default, *(i for i, _ in available)):
            if index is not None and index not in candidates and any(index == i for i, _ in available):
                candidates.append(index)
        for index in candidates:
            info = devices[index]
            for rate in dict.fromkeys([SAMPLE_RATE, int(round(info["default_samplerate"])), 48_000, 44_100]):
                try:
                    sd.check_input_settings(device=index, samplerate=rate, channels=CHANNELS, dtype="int16")
                    return index, rate
                except Exception as exc:
                    logger.debug("Device %s rejects %s Hz mono: %s", index, rate, exc)
        raise RuntimeError("Микрофоны найдены, но нет совместимого формата записи.")

    @staticmethod
    def _resample(audio: np.ndarray, source_rate: int) -> np.ndarray:
        if source_rate == SAMPLE_RATE or audio.size == 0:
            return audio
        count = max(1, round(audio.size * SAMPLE_RATE / source_rate))
        return np.interp(np.linspace(0, audio.size - 1, count), np.arange(audio.size), audio).astype(audio.dtype)

    def _status(self, message: str) -> None:
        self.status_callback(message)

    @staticmethod
    def _contains_wake_word(text: str) -> bool:
        words = re.findall(r"[a-zа-яё]+", text.casefold())
        if WAKE_ALIASES.intersection(words) or any(
            f"{first} {second}" in WAKE_ALIASES for first, second in zip(words, words[1:])
        ):
            return True
        return any(
            5 <= len(word) <= 7
            and SequenceMatcher(None, word.replace("э", "е"), "нексус").ratio() >= WAKE_SIMILARITY
            for word in words
        )

    @contextmanager
    def capture(self):
        """Keep one device open across commands."""
        self._ring = AudioRing()
        overflow = Event()

        def on_audio(data, frames, timing, status) -> None:
            if status.input_overflow:
                overflow.set()
            self._ring.push(data)

        with sd.RawInputStream(
            device=self.input_device, samplerate=self.input_rate,
            blocksize=round(self.input_rate * BLOCK_SECONDS), channels=CHANNELS,
            dtype="int16", callback=on_audio,
        ):
            self._stream_open = True
            self._overflow = overflow
            logger.info("Mic stream open: device=%s rate=%s ring=%.1f s",
                        self.input_device, self.input_rate, RING_SECONDS)
            try:
                yield
            finally:
                self._stream_open = False
                self.level_callback(0.0)

    @contextmanager
    def pause_for_playback(self):
        self._ring.pause()
        self.level_callback(0.0)
        try:
            yield
        finally:
            try:
                self._ring.clear()
                for recognizer in self._decoders.values():
                    try:
                        recognizer.Reset()
                    except Exception:
                        logger.exception("Vosk reset failed; rebuilding recognizer.")
                self._decoders.clear()
                self._audio_start = self._wake_end = self._ring.next
                self.command_noise_floor = 0.0
                self._overflow.clear()
            finally:
                self._ring.resume()
            logger.info("Microphone ring and Vosk reset after playback.")

    def _samples(self, data: bytes) -> tuple[np.ndarray, float]:
        raw = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
        return _center_and_measure(self._resample(raw, self.input_rate))

    def wait_for_wake_word(self, stop_event: Event | None = None,
                           active_event: Event | None = None) -> bool:
        def create_decoders():
            decoders = {"grammar": KaldiRecognizer(self.wake_model, SAMPLE_RATE, self.wake_grammar)}
            if self.wake_needs_open_vocab:
                decoders["open vocabulary"] = KaldiRecognizer(self.wake_model, SAMPLE_RATE)
            for recognizer in decoders.values():
                recognizer.SetWords(True)
                recognizer.SetPartialWords(True)
            return decoders

        if not self._stream_open:
            raise RuntimeError("Поток микрофона не открыт.")
        cursor = origin = self._ring.next
        decoders = create_decoders()
        self._decoders = decoders
        level_log_at = 0.0
        recent_levels: deque[float] = deque(maxlen=100)
        while (item := self._ring.read(cursor, (stop_event, True), (active_event, False))) is not None:
            index, data = item
            if index != cursor:
                origin = index
                decoders = create_decoders()
                self._decoders = decoders
                recent_levels.clear()
            cursor = index + 1
            samples, level = self._samples(data)
            self.level_callback(level)
            amplified, gain = _normalize_input(samples, level)
            recent_levels.append(level)
            now = time.monotonic()
            if now >= level_log_at:
                if self._overflow.is_set():
                    logger.warning("PortAudio reported an input overflow.")
                    self._overflow.clear()
                logger.info("Wake mic input RMS=%.1f gain=%.1fx (int16 scale)", level * 32768, gain)
                level_log_at = now + 5
            chunk = np.rint(amplified * 32768.0).astype("<i2").tobytes()
            for mode, recognizer in decoders.items():
                final = recognizer.AcceptWaveform(chunk)
                result = json.loads(recognizer.Result() if final else recognizer.PartialResult())
                text = result.get("text" if final else "partial", "")
                if not self._contains_wake_word(text):
                    continue
                words = result.get("result" if final else "partial_result", [])
                end_seconds = next((
                    word["end"] for word in words
                    if "end" in word and self._contains_wake_word(word.get("word", ""))
                ), None)
                lookback = round(RING_SECONDS / BLOCK_SECONDS)
                earliest = max(origin, cursor - lookback)
                estimated = origin + round(end_seconds / BLOCK_SECONDS) if end_seconds is not None else earliest
                self._wake_end = min(cursor, max(earliest, estimated))
                self._audio_start = max(earliest, self._wake_end - 4) if end_seconds is not None else earliest
                self.command_noise_floor = float(np.percentile(recent_levels, 25)) if len(recent_levels) >= 10 else 0.0
                logger.info("Wake word detected (%s): %r, retained audio=%.0f ms, timed=%s",
                            mode, text, (cursor - self._audio_start) * BLOCK_SECONDS * 1000,
                            end_seconds is not None)
                return True
        return False

    def record_until_silence(self, stop_event: Event | None = None,
                             active_event: Event | None = None) -> np.ndarray:
        frames: list[np.ndarray] = []
        silence_needed = math.ceil(SILENCE_DURATION_SECONDS / BLOCK_SECONDS)
        speech_frames = silence_frames = 0
        first_speech = 0
        voiced_rms = 0.0
        threshold = max(SILENCE_RMS_THRESHOLD, self.command_noise_floor * 1.22)
        cursor = self._audio_start
        capture_started = time.perf_counter()
        self._status("listening")
        while cursor < self._wake_end + math.ceil(MAX_RECORDING_SECONDS / BLOCK_SECONDS):
            item = self._ring.read(cursor, (stop_event, True), (active_event, False))
            if item is None:
                return np.empty(0, dtype=np.float32)
            index, data = item
            cursor = index + 1
            mono, rms = self._samples(data)
            self.level_callback(rms)
            frames.append(mono)
            if index < self._wake_end:
                continue
            if rms >= threshold:
                if not speech_frames:
                    first_speech = len(frames) - 1
                speech_frames += 1
                voiced_rms = max(voiced_rms, rms)
                silence_frames = 0
            elif speech_frames:
                silence_frames += 1
                if silence_frames >= silence_needed:
                    break
            elif (index - self._wake_end) * BLOCK_SECONDS >= COMMAND_START_TIMEOUT_SECONDS:
                break
        self.level_callback(0.0)
        logger.info("Capture elapsed_ms=%.1f silence_ms=%.0f raw_threshold=%.1f speech_ms=%.0f",
                    (time.perf_counter() - capture_started) * 1000,
                    silence_frames * BLOCK_SECONDS * 1000, threshold * 32768,
                    speech_frames * BLOCK_SECONDS * 1000)
        if speech_frames * BLOCK_SECONDS < MIN_SPEECH_SECONDS:
            return np.empty(0, dtype=np.float32)
        padding = round(0.18 / BLOCK_SECONDS)
        end = len(frames) - max(0, silence_frames - padding)
        audio, rms = _center_and_measure(np.concatenate(frames[max(0, first_speech - padding):end]))
        audio, gain = _normalize_for_stt(audio, voiced_rms, threshold)
        logger.info("STT normalization input_rms=%.1f gain=%.1fx peak_dbfs=%.1f",
                    rms * 32768, gain, 20 * math.log10(max(1e-9, float(np.max(np.abs(audio))))))
        return audio

    def _offline_model(self):
        if self.whisper_model is None:
            from faster_whisper import WhisperModel

            size, device, compute_type = self.whisper_options
            local_model = APP_DIR / "models" / f"faster-whisper-{size}"
            model_source = str(local_model) if (local_model / "model.bin").is_file() else size
            self.whisper_model = WhisperModel(model_source, device=device, compute_type=compute_type,
                                              local_files_only=True, cpu_threads=4)
        return self.whisper_model

    def _transcribe(self, audio: np.ndarray) -> tuple[str, str]:
        if OFFLINE_STT:
            segments, _ = self._offline_model().transcribe(
                audio, language=self.language, beam_size=1, vad_filter=True,
                condition_on_previous_text=False, initial_prompt=COMMAND_PROMPT,
            )
            return " ".join(segment.text.strip() for segment in segments).strip(), "whisper-tiny"
        pcm = np.rint(audio * 32768.0).astype("<i2").tobytes()
        data = sr.AudioData(pcm, SAMPLE_RATE, 2)
        if self.groq is not None:
            wav = data.get_wav_data()
            for attempt in range(1, 3):
                started = time.perf_counter()
                try:
                    result = self.groq.audio.transcriptions.create(
                        file=("command.wav", wav), model="whisper-large-v3-turbo",
                        language="ru", prompt=COMMAND_PROMPT, temperature=0, timeout=GROQ_STT_TIMEOUT,
                    )
                    return result.text, "groq"
                except APIError as error:
                    logger.warning("STT Groq attempt=%d elapsed_ms=%.1f error=%s",
                                   attempt, (time.perf_counter() - started) * 1000, type(error).__name__)
                    retryable = isinstance(error, APIConnectionError) or (
                        isinstance(error, APIStatusError) and (
                            error.status_code in {408, 409, 429} or error.status_code >= 500
                        )
                    )
                    if not retryable:
                        break
            logger.info("STT falling back from Groq to Google.")
        try:
            return self.google.recognize_google(data, language="ru-RU", endpoint=GOOGLE_STT_URL), "google"
        except sr.UnknownValueError:
            return "", "google-no-match"
        except (sr.RequestError, OSError) as error:
            raise SpeechServiceUnavailable("Сервисы распознавания речи недоступны. Попробуйте ещё раз.") from error

    def listen_and_transcribe(self, stop_event: Event | None = None,
                              active_event: Event | None = None) -> str:
        audio = self.record_until_silence(stop_event, active_event)
        if audio.size == 0:
            return ""
        self._status("thinking")
        started_at = time.perf_counter()
        provider = "failed"
        try:
            text, provider = self._transcribe(audio)
            return _strip_wake_prefix(text)
        finally:
            logger.info("STT provider=%s elapsed_ms=%.1f audio_ms=%.0f",
                        provider, (time.perf_counter() - started_at) * 1000, audio.size / SAMPLE_RATE * 1000)

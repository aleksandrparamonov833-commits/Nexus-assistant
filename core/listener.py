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
from dataclasses import dataclass
from pathlib import Path
from threading import Condition, Event, Lock, Thread
import numpy as np
import sounddevice as sd
import speech_recognition as sr
from openai import APIError, OpenAI
from faster_whisper import WhisperModel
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
MAX_COMMAND_GAIN = 16.0
NORMALIZED_PEAK = 0.95
RING_SECONDS = 1.2
BLOCK_SECONDS = FRAME_DURATION_MS / 1000
STT_TIMEOUT = 1.5
GOOGLE_STT_URL = "https://www.google.com/speech-api/v2/recognize"
HIGH_PASS_HZ = 90.0
CALIBRATION_BLOCKS = math.ceil(0.5 / BLOCK_SECONDS)
COMMAND_PROMPT = (
    "Нексус, открой телеграм, хром, ютуб, громкость, яркость, "
    "заряд батареи, загрузка процессора, выключи, поставь на паузу"
)


def _center_and_measure(audio: np.ndarray) -> tuple[np.ndarray, float]:
    if audio.size == 0:
        return audio, 0.0
    centered = audio - np.mean(audio)
    return centered, float(np.sqrt(np.mean(np.square(centered))))


def _normalize_input(audio: np.ndarray, rms: float, *,
                     gain_limit: float = MAX_INPUT_GAIN) -> tuple[np.ndarray, float]:
    if rms == 0.0:
        return audio, 1.0
    gain = min(gain_limit, max(1.0, TARGET_RMS / rms))
    return _soft_limit(audio * gain), gain


def _soft_limit(amplified: np.ndarray) -> np.ndarray:
    if not amplified.size or np.max(np.abs(amplified)) <= 0.7:
        return amplified
    magnitude = np.abs(amplified)
    # Compress only peaks above the knee, with a smooth approach to the ceiling.
    knee = 0.7
    headroom = NORMALIZED_PEAK - knee
    compressed = knee + headroom * np.tanh((magnitude - knee) / headroom)
    return np.copysign(np.where(magnitude > knee, compressed, magnitude), amplified)


@dataclass(frozen=True)
class AudioFrame:
    samples: np.ndarray
    rms: float
    impulse: bool


class HighPass:
    """First-order high-pass with continuous state across microphone blocks."""

    def __init__(self) -> None:
        self.previous_input = 0.0
        self.previous_output = 0.0
        self.coefficient = math.exp(-2 * math.pi * HIGH_PASS_HZ / SAMPLE_RATE)
        self.powers = self.coefficient ** np.arange(1, round(SAMPLE_RATE * BLOCK_SECONDS) + 2)

    def apply(self, audio: np.ndarray) -> AudioFrame:
        if not audio.size:
            return AudioFrame(audio, 0.0, False)
        powers = self.powers[:audio.size]
        differences = np.diff(audio, prepend=self.previous_input)
        output = powers * (self.previous_output + np.cumsum(differences * self.coefficient / powers))
        self.previous_input = float(audio[-1])
        self.previous_output = float(output[-1])
        filtered = output.astype(np.float32)
        rms = float(np.sqrt(np.mean(np.square(filtered))))
        magnitude = np.abs(filtered)
        impulse = bool(rms >= SILENCE_RMS_THRESHOLD and magnitude.max() > 6 * rms
                       and np.count_nonzero(magnitude >= rms) < 0.11 * filtered.size)
        return AudioFrame(filtered, rms, impulse)


class NoiseProfile:
    def __init__(self) -> None:
        self.calibration: list[float] = []
        self.floor = 0.0

    @property
    def threshold(self) -> float:
        return max(SILENCE_RMS_THRESHOLD, self.floor * 1.6)

    def observe(self, frame: AudioFrame) -> None:
        if len(self.calibration) < CALIBRATION_BLOCKS:
            if not frame.impulse:
                self.calibration.append(frame.rms)
                if len(self.calibration) == CALIBRATION_BLOCKS:
                    self.floor = float(np.percentile(self.calibration, 30))
                    logger.info("Mic calibration noise_rms=%.1f threshold=%.1f",
                                self.floor * 32768, self.threshold * 32768)
        elif not frame.impulse and frame.rms <= self.threshold:
            self.floor = 0.97 * self.floor + 0.03 * frame.rms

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
        self._blocks: deque[AudioFrame] = deque(maxlen=round(RING_SECONDS / BLOCK_SECONDS))
        self._ready = Condition()
        self._next = 0

    @property
    def next(self) -> int:
        with self._ready:
            return self._next

    def push(self, data: AudioFrame) -> None:
        with self._ready:
            self._blocks.append(data)
            self._next += 1
            self._ready.notify()

    def read(self, cursor: int, *events: tuple[Event | None, bool]) -> tuple[int, AudioFrame] | None:
        deadline = time.monotonic() + 1.5
        with self._ready:
            while True:
                if any(event is not None and event.is_set() == value for event, value in events):
                    return None
                if cursor < self._next:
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
        self.whisper_model: WhisperModel | None = None
        self.whisper_options = (model_size, device, compute_type)
        self.command_threshold = SILENCE_RMS_THRESHOLD
        self._ring = AudioRing()
        self._audio_start = 0
        self._wake_end = 0
        self._stream_open = False
        self._whisper_lock = Lock()
        self._retry_online_at = 0.0
        self.google = sr.Recognizer()
        self.google.operation_timeout = STT_TIMEOUT
        self.groq = (
            OpenAI(api_key=GROQ_API_KEY, base_url="https://api.groq.com/openai/v1",
                   timeout=STT_TIMEOUT, max_retries=0)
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
        """Keep one input stream open across wake word, command, and barge-in."""
        self._ring = AudioRing()
        overflow = Event()
        filter_ = HighPass()
        self.noise = NoiseProfile()

        def on_audio(data, frames, timing, status) -> None:
            if status.input_overflow:
                overflow.set()
                filter_.previous_input = filter_.previous_output = 0.0
            raw = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
            self._ring.push(filter_.apply(self._resample(raw, self.input_rate)))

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
        level_log_at = 0.0
        gain = 1.0
        while (item := self._ring.read(cursor, (stop_event, True), (active_event, False))) is not None:
            index, frame = item
            if index != cursor:
                origin = index
                decoders = create_decoders()
                gain = 1.0
            cursor = index + 1
            self.noise.observe(frame)
            self.level_callback(frame.rms)
            above_noise = not frame.impulse and frame.rms >= self.noise.threshold
            target_gain = min(MAX_INPUT_GAIN, max(1.0, TARGET_RMS / frame.rms)) if above_noise else 1.0
            next_gain = gain + (target_gain - gain) * (0.65 if target_gain < gain else 0.25)
            curve = np.linspace(gain, next_gain, frame.samples.size, dtype=np.float32)
            noise_gain = 1.0 if above_noise else (0.12 if frame.impulse else 0.45)
            amplified = _soft_limit(frame.samples * curve * noise_gain)
            gain = next_gain
            now = time.monotonic()
            if now >= level_log_at:
                if self._overflow.is_set():
                    logger.warning("PortAudio reported an input overflow.")
                    self._overflow.clear()
                logger.info("Wake mic input RMS=%.1f threshold=%.1f gain=%.1fx (int16 scale)",
                            frame.rms * 32768, self.noise.threshold * 32768, gain)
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
                self.command_threshold = self.noise.threshold
                logger.info("Wake word detected (%s): %r, retained audio=%.0f ms, timed=%s",
                            mode, text, (cursor - self._audio_start) * BLOCK_SECONDS * 1000,
                            end_seconds is not None)
                return True
        return False

    def record_until_silence(self, stop_event: Event | None = None,
                             active_event: Event | None = None,
                             ready_signal: Callable[[], None] | None = None) -> np.ndarray:
        frames: list[np.ndarray] = []
        silence_needed = math.ceil(SILENCE_DURATION_SECONDS / BLOCK_SECONDS)
        speech_frames = silence_frames = 0
        consecutive_voice = 0
        first_speech = 0
        cue_sent = False
        threshold = self.command_threshold
        cursor = self._audio_start
        capture_started = time.perf_counter()
        self._status("listening")
        while cursor < self._wake_end + math.ceil(MAX_RECORDING_SECONDS / BLOCK_SECONDS):
            item = self._ring.read(cursor, (stop_event, True), (active_event, False))
            if item is None:
                return np.empty(0, dtype=np.float32)
            index, frame = item
            cursor = index + 1
            self.level_callback(frame.rms)
            frames.append(frame.samples * 0.2 if frame.impulse else frame.samples)
            if index < self._wake_end:
                continue
            voiced = not frame.impulse and frame.rms >= threshold
            consecutive_voice = consecutive_voice + 1 if voiced else 0
            if consecutive_voice >= 2:
                if not speech_frames:
                    first_speech = len(frames) - 2
                speech_frames += 2 if consecutive_voice == 2 else 1
                silence_frames = 0
            elif speech_frames:
                silence_frames += 1
                if silence_frames >= silence_needed:
                    break
            elif (index - self._wake_end) * BLOCK_SECONDS >= COMMAND_START_TIMEOUT_SECONDS:
                break
            elif ready_signal and not cue_sent and index >= self._wake_end + 6 and cursor >= self._ring.next:
                cue_sent = True
                Thread(target=ready_signal, name="nexus-ready-cue", daemon=True).start()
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
        audio, gain = _normalize_input(audio, rms, gain_limit=MAX_COMMAND_GAIN)
        logger.info("Command mic input RMS=%.1f gain=%.1fx (int16 scale)", rms * 32768, gain)
        return audio

    def warmup(self) -> None:
        try:
            self._offline_model()
        except Exception:
            logger.exception("Could not preload offline STT model.")

    def _offline_model(self) -> WhisperModel:
        with self._whisper_lock:
            if self.whisper_model is None:
                size, device, compute_type = self.whisper_options
                local_model = APP_DIR / "models" / f"faster-whisper-{size}"
                model_source = str(local_model) if (local_model / "model.bin").is_file() else size
                self.whisper_model = WhisperModel(model_source, device=device, compute_type=compute_type,
                                                   local_files_only=True, cpu_threads=4)
        return self.whisper_model

    def _transcribe(self, audio: np.ndarray) -> tuple[str, str]:
        if not OFFLINE_STT and time.monotonic() >= self._retry_online_at:
            started_at = time.perf_counter()
            provider = "groq" if self.groq else "google"
            pcm = np.rint(audio * 32768.0).astype("<i2").tobytes()
            data = sr.AudioData(pcm, SAMPLE_RATE, 2)
            try:
                if self.groq:
                    result = self.groq.audio.transcriptions.create(
                        file=("command.wav", data.get_wav_data()), model="whisper-large-v3-turbo",
                        language="ru", prompt=COMMAND_PROMPT, temperature=0,
                    )
                    return result.text, provider
                return self.google.recognize_google(data, language="ru-RU", endpoint=GOOGLE_STT_URL), provider
            except sr.UnknownValueError:
                logger.info("STT provider=%s no match; trying local tiny.", provider)
            except (sr.RequestError, APIError, OSError) as error:
                self._retry_online_at = time.monotonic() + 15
                logger.warning("STT provider=%s online_failed elapsed_ms=%.1f type=%s",
                               provider, (time.perf_counter() - started_at) * 1000, type(error).__name__)
        segments, _ = self._offline_model().transcribe(
            audio, language=self.language, beam_size=1, vad_filter=True,
            condition_on_previous_text=False, initial_prompt=COMMAND_PROMPT,
        )
        return " ".join(segment.text.strip() for segment in segments).strip(), "whisper-tiny"

    def listen_and_transcribe(self, stop_event: Event | None = None,
                              active_event: Event | None = None,
                              ready_signal: Callable[[], None] | None = None) -> str:
        audio = self.record_until_silence(stop_event, active_event, ready_signal)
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

"""Interruptible background speech playback with edge-tts and Windows MCI."""
from __future__ import annotations
import asyncio
import ctypes
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path

import edge_tts
from config import APP_DIR, TTS_VOICE

logger = logging.getLogger("nexus.tts")
CONFIRMATION_RATE = "+10%"
SHORT_RESPONSES = {
    "Выполняю": "execute", "Открываю": "open", "Готово": "ready",
    "Сделано": "done", "Секунду": "moment", "Слушаю": "listening",
    "Запускаю": "launch", "Принято": "accepted", "Подключаюсь": "connecting",
    "Ищу на Ютубе": "youtube", "Звук выключен": "mute", "Звук включён": "unmute",
    "Ставлю на паузу": "pause", "Продолжаю": "resume", "Следующий трек": "next-track",
}


def _valid_audio(path: Path) -> bool:
    try:
        return path.stat().st_size > 100
    except OSError:
        return False


async def prepare_cache(folder: Path, voice: str) -> tuple[int, int]:
    folder.mkdir(parents=True, exist_ok=True)
    slots = asyncio.Semaphore(3)

    async def generate(phrase: str, name: str) -> bool:
        target = folder / f"{name}.mp3"
        if _valid_audio(target):
            return True
        pending = folder / f".{name}.{uuid.uuid4().hex}.tmp"
        try:
            async with slots:
                speech = edge_tts.Communicate(
                    phrase, voice, rate=CONFIRMATION_RATE, connect_timeout=6, receive_timeout=12,
                )
                await asyncio.wait_for(speech.save(str(pending)), timeout=18)
                if _valid_audio(pending):
                    pending.replace(target)
                    return True
        except Exception as error:
            logger.warning("TTS cache phrase=%s failed: %s", name, type(error).__name__)
        finally:
            pending.unlink(missing_ok=True)
        return False

    # Probe one missing phrase before submitting the whole batch if the service is down.
    missing = [(phrase, name) for phrase, name in SHORT_RESPONSES.items()
               if not _valid_audio(folder / f"{name}.mp3")]
    if missing and await generate(*missing[0]):
        await asyncio.gather(*(generate(*item) for item in missing[1:]))
    ready = sum(_valid_audio(folder / f"{name}.mp3") for name in SHORT_RESPONSES.values())
    return ready, len(SHORT_RESPONSES)

class Speaker:
    def __init__(self, voice: str = TTS_VOICE) -> None:
        self.voice = voice
        self._lock = threading.Lock()
        self._active_alias: str | None = None
        self._cancel_current: threading.Event | None = None
        self._threads: set[threading.Thread] = set()
        self.cache_dir = APP_DIR / "assets" / "cache_tts" / f"{voice}-fast"
        self.windows_cache = APP_DIR / "assets" / "cache_tts" / "windows-ru"

    def warmup(self) -> None:
        started = time.perf_counter()
        try:
            ready, total = asyncio.run(prepare_cache(self.cache_dir, self.voice))
            logger.info("TTS cache voice=%s rate=%s ready=%s/%s elapsed_ms=%.1f",
                        self.voice, CONFIRMATION_RATE, ready, total, (time.perf_counter() - started) * 1000)
        except Exception:
            logger.warning("TTS cache incomplete; local speech remains available.", exc_info=True)

    def speak(self, text: str, *, cue: str | None = None, local: bool = False) -> threading.Thread | None:
        text = text.strip()
        if not text:
            return None
        self.stop()
        cancelled = threading.Event()
        thread = threading.Thread(
            target=self._worker, args=(text, cue, local, cancelled, time.perf_counter()),
            name="nexus-tts", daemon=True,
        )
        with self._lock:
            self._cancel_current = cancelled
            self._threads.add(thread)
        thread.start()
        return thread

    def stop(self) -> None:
        with self._lock:
            cancel = self._cancel_current
            alias = self._active_alias
            if cancel:
                cancel.set()
        if alias:
            try:
                self._mci(f"stop {alias}")
            except RuntimeError:
                pass  # The playback thread may have closed the alias concurrently.

    def _worker(self, text: str, cue: str | None, local: bool,
                cancelled: threading.Event, started: float) -> None:
        source = "edge"
        try:
            name = SHORT_RESPONSES.get((cue or text).rstrip(".!?…"))
            cached = self.cache_dir / f"{name}.mp3" if name else None
            if cached and not _valid_audio(cached):
                cached = self.windows_cache / f"{name}.wav"
            if cancelled.is_set():
                return
            if cached and _valid_audio(cached):
                source = "dmitry-cache" if cached.suffix == ".mp3" else "windows-cache"
                self._play_file(str(cached), cancelled, started, source)
            elif local:
                source = "windows"
                self._speak_windows(text, cancelled, started)
            else:
                asyncio.run(self._synthesize_and_play(text, cancelled, started))
        except Exception:
            if not cancelled.is_set():
                logger.exception("TTS playback failed source=%s", source)
        finally:
            logger.info("TTS source=%s elapsed_ms=%.1f cancelled=%s",
                        source, (time.perf_counter() - started) * 1000, cancelled.is_set())
            with self._lock:
                self._threads.discard(threading.current_thread())
                if self._cancel_current is cancelled:
                    self._cancel_current = None

    async def _synthesize_and_play(self, text: str, cancelled: threading.Event, started: float) -> None:
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as temp:
                temp_path = temp.name
            await asyncio.wait_for(edge_tts.Communicate(text, self.voice).save(temp_path), timeout=12)
            if not cancelled.is_set():
                self._play_file(temp_path, cancelled, started, "edge")
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    @staticmethod
    def _speak_windows(text: str, cancelled: threading.Event, started: float) -> None:
        import comtypes
        from comtypes.client import CreateObject

        comtypes.CoInitialize()
        try:
            voice = CreateObject("SAPI.SpVoice", dynamic=True)
            russian = voice.GetVoices("Language=419")
            if russian.Count:
                voice.Voice = russian.Item(0)
            if not cancelled.is_set():
                voice.Speak(text, 1)
                logger.info("TTS playback_start source=windows elapsed_ms=%.1f", (time.perf_counter() - started) * 1000)
                while not voice.WaitUntilDone(40):
                    if cancelled.is_set():
                        voice.Speak("", 3)
                        break
        finally:
            comtypes.CoUninitialize()

    def _play_file(self, path: str, cancelled: threading.Event, started: float, source: str) -> None:
        alias = "nexus_" + uuid.uuid4().hex
        driver = "waveaudio" if path.lower().endswith(".wav") else "mpegvideo"
        self._mci(f'open "{os.path.abspath(path)}" type {driver} alias {alias}')
        with self._lock:
            self._active_alias = alias
        try:
            if cancelled.is_set():
                return
            self._mci(f"play {alias}")
            logger.info("TTS playback_start source=%s elapsed_ms=%.1f", source, (time.perf_counter() - started) * 1000)
            while not cancelled.wait(0.05):
                status = self._mci(f"status {alias} mode", query=True)
                if status not in {"playing", "seeking"}:
                    break
        finally:
            self._mci(f"close {alias}")
            with self._lock:
                if self._active_alias == alias:
                    self._active_alias = None

    @staticmethod
    def _mci(command: str, query: bool = False) -> str:
        winmm = ctypes.WinDLL("winmm")
        send = winmm.mciSendStringW
        send.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
        send.restype = ctypes.c_uint
        buffer = ctypes.create_unicode_buffer(128) if query else None
        error = send(command, buffer, len(buffer) if buffer else 0, None)
        if error:
            raise RuntimeError(f"Windows audio playback failed (MCI {error}).")
        return buffer.value if buffer else ""

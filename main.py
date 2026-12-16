"""NEXUS desktop application and assistant lifecycle."""

from __future__ import annotations

import io
import logging
import sys
import threading
import time
import winsound
from logging.handlers import RotatingFileHandler
from queue import Empty, SimpleQueue

from config import LOG_DIR


class WindowLogHandler(logging.Handler):
    def __init__(self, events: SimpleQueue) -> None:
        super().__init__()
        self.events = events

    def emit(self, record: logging.LogRecord) -> None:
        self.events.put(("log", self.format(record)))


class LogStream(io.TextIOBase):
    """Keep incidental Python stdout and stderr in the application log."""

    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level
        self.logger = logging.getLogger("nexus.output")
        self.pending = threading.local()

    @property
    def encoding(self) -> str:
        return "utf-8"

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        lines = (getattr(self.pending, "text", "") + text).replace("\r", "\n").split("\n")
        self.pending.text = lines.pop()
        for line in lines:
            if line.strip():
                self.logger.log(self.level, "%s", line)
        return len(text)

    def flush(self) -> None:
        text = getattr(self.pending, "text", "")
        self.pending.text = ""
        if text.strip():
            self.logger.log(self.level, "%s", text)


def configure_logging(events: SimpleQueue) -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    file_handler = RotatingFileHandler(
        LOG_DIR / "nexus.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8",
    )
    window_handler = WindowLogHandler(events)
    for handler in (file_handler, window_handler):
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[file_handler, window_handler], force=True)
    logging.raiseExceptions = False
    logging.captureWarnings(True)
    sys.stdout = LogStream(logging.INFO)
    sys.stderr = LogStream(logging.ERROR)
    return logging.getLogger("nexus")


class NexusApp:
    def __init__(self, logger: logging.Logger, events: SimpleQueue) -> None:
        from core.window import NexusWindow

        self.log = logger
        self.events = events
        self.active = threading.Event()
        self.active.set()
        self.shutdown = threading.Event()
        self.tray_ready = threading.Event()
        self.speaker = None
        self.icon = None
        self.failed = False
        self.phase = "starting"
        self.displayed = None
        self.mic_sample = (0.0, 0.0)
        self.window = NexusWindow(toggle=self._toggle, minimize=self._minimize, exit_app=self._exit)
        self.window.report_callback_exception = self._window_error
        self.worker = threading.Thread(target=self._run, name="nexus-listener", daemon=True)
        self.tray_worker = threading.Thread(target=self._run_tray, name="nexus-tray", daemon=True)

    def _window_error(self, error_type, error, traceback) -> None:
        self.log.error("Ошибка интерфейса.", exc_info=(error_type, error, traceback))

    def _set_status(self, phase: str) -> None:
        self.events.put(("status", phase))

    def _set_level(self, level: float) -> None:
        self.mic_sample = (level, time.monotonic())

    def _set_active(self, active: bool) -> None:
        if self.failed or self.shutdown.is_set():
            return
        if active:
            self.active.set()
        else:
            self.active.clear()
            if self.speaker is not None:
                self.speaker.stop()
        self.log.info("Прослушивание %s.", "включено" if active else "приостановлено")

    def _toggle(self) -> None:
        self._set_active(not self.active.is_set())

    def _minimize(self) -> None:
        if self.tray_ready.is_set():
            self.window.withdraw()
        else:
            self.window.iconify()
            self.log.info("Трей недоступен. Окно свёрнуто в панель задач.")

    def _restore(self) -> None:
        self.window.deiconify()
        self.window.lift()
        self.window.focus_force()

    def _exit(self) -> None:
        self.shutdown.set()
        self.window.quit()

    def _confirm_power(self, prompt: str) -> bool:
        replied = threading.Event()
        decision = []
        self.events.put(("confirm", (prompt, replied, decision)))
        while not replied.wait(0.2):
            if self.shutdown.is_set() or not self.active.is_set():
                return False
        return bool(decision and decision[0]) and not self.shutdown.is_set() and self.active.is_set()

    def _run_tray(self) -> None:
        import pystray
        from PIL import Image, ImageDraw
        from core.tray import WindowsTrayIcon

        def post(event: str):
            return lambda: self.events.put((event, None))

        def setup(icon) -> None:
            try:
                if self.shutdown.is_set():
                    icon.stop()
                    return
                icon.visible = True
                self.tray_ready.set()
                self.log.info("Значок NEXUS добавлен в трей.")
                if self.shutdown.is_set():
                    icon.stop()
            except Exception:
                self.log.exception("Не удалось показать значок в трее.")
                icon.stop()

        try:
            image = Image.new("RGBA", (64, 64), (10, 20, 34, 255))
            draw = ImageDraw.Draw(image)
            draw.rounded_rectangle((4, 4, 60, 60), radius=15, outline="#54E8E1", width=3)
            draw.line([(20, 44), (20, 21), (44, 44), (44, 21)], fill="#54E8E1", width=4)
            self.icon = WindowsTrayIcon(
                "NEXUS", image, "NEXUS",
                menu=pystray.Menu(
                    pystray.MenuItem("Открыть NEXUS", post("restore"), default=True),
                    pystray.MenuItem("Слушать", post("resume")),
                    pystray.MenuItem("Пауза", post("pause")),
                    pystray.MenuItem("Выход", post("exit")),
                ),
            )
            self.icon.run(setup=setup)
        except Exception:
            self.log.exception("Не удалось запустить системный трей.")
        finally:
            was_ready = self.tray_ready.is_set()
            self.tray_ready.clear()
            if was_ready and not self.shutdown.is_set():
                self.events.put(("tray_lost", None))

    def _poll(self) -> None:
        entries = []
        for _ in range(150):
            try:
                kind, value = self.events.get_nowait()
            except Empty:
                break
            if kind == "status":
                self.phase = value
            elif kind == "log":
                entries.append(value)
            elif kind == "turn":
                self.window.add_turn(*value)
            elif kind == "confirm":
                prompt, replied, decision = value
                try:
                    if self.active.is_set() and not self.shutdown.is_set():
                        self._restore()
                        decision.append(self.window.confirm_power(prompt))
                finally:
                    replied.set()
            elif kind == "restore":
                self._restore()
            elif kind == "tray_lost" and self.window.state() == "withdrawn":
                self._restore()
            elif kind == "resume":
                self._set_active(True)
            elif kind == "pause":
                self._set_active(False)
            elif kind == "exit":
                self._exit()
                return
        if entries:
            self.window.add_logs(entries)
        active = self.active.is_set()
        phase = self.phase if active or self.failed else "paused"
        if (phase, active) != self.displayed:
            self.window.set_status(phase, active=active)
            if self.failed:
                self.window.toggle_button.configure(state="disabled")
            self.displayed = (phase, active)
        level, when = self.mic_sample
        mic_active = phase in {"waiting", "listening"} and time.monotonic() - when < 0.4
        self.window.show_level(level, mic_active)
        self.window.after(65, self._poll)

    def _beep(self) -> None:
        signals = (
            ("Beep", lambda: winsound.Beep(1000, 150)),
            ("SystemExclamation", lambda: winsound.PlaySound(
                "SystemExclamation", winsound.SND_ALIAS | winsound.SND_NODEFAULT | winsound.SND_SYNC,
            )),
            ("MessageBeep", winsound.MessageBeep),
        )
        for name, play in signals:
            try:
                play()
            except (RuntimeError, OSError) as error:
                self.log.warning("Ready signal %s failed: %s", name, error)
            else:
                self.log.info("Ready signal played via %s", name)
                return
        self.log.error("Windows could not play the ready signal.")

    def _record_command(self) -> str:
        if not self.active.is_set() or self.shutdown.is_set():
            return ""
        # A continuous phrase may contain no silence between the name and command.
        threading.Thread(target=self._beep, name="nexus-ready-cue", daemon=True).start()
        text = self.listener.listen_and_transcribe(self.shutdown, self.active)
        if text and self.active.is_set() and not self.shutdown.is_set():
            self.log.info("Распознано: %s", text)
            self.events.put(("turn", ("user", text)))
            return text
        return ""

    def _speak_response(self, text: str, *, local: bool, cue: str | None) -> bool:
        if self.shutdown.is_set() or not self.active.is_set():
            return False
        self._set_status("speaking")
        with self.listener.pause_for_playback():
            speech = self.speaker.speak(text, local=local, cue=cue)
            if speech is None:
                return True
            deadline = time.monotonic() + 48.0
            while speech.is_alive():
                if self.shutdown.is_set() or not self.active.is_set() or time.monotonic() >= deadline:
                    self.speaker.stop()
                    self.log.warning("Audio playback cancelled or exceeded its deadline.")
                    speech.join(timeout=0.25)
                    return False
                speech.join(timeout=0.08)
            return True

    def _run(self) -> None:
        try:
            from core.brain import Brain
            from core.listener import Listener
            from core.speaker import Speaker

            self.brain = Brain(confirm_power=self._confirm_power)
            self.listener = Listener(status_callback=self._set_status, level_callback=self._set_level)
            self.speaker = Speaker()
            threading.Thread(target=self.speaker.warmup, name="nexus-tts-cache", daemon=True).start()
            self.log.info("NEXUS готов к работе.")
        except Exception:
            self.failed = True
            self.active.clear()
            self.log.exception("Не удалось инициализировать NEXUS.")
            self._set_status("error")
            return

        index_started = False
        while not self.shutdown.is_set():
            if not self.active.is_set():
                self.active.wait(0.2)
                continue
            try:
                with self.listener.capture():
                    if not index_started:
                        self.brain.warmup()
                        index_started = True
                    self._run_session()
            except Exception:
                self.log.exception("Ошибка потока микрофона.")
                self._set_status("error")
                self.shutdown.wait(1)

    def _run_session(self) -> None:
        from core.listener import SpeechServiceUnavailable

        while self.active.is_set() and not self.shutdown.is_set():
            self._set_status("waiting")
            if not self.listener.wait_for_wake_word(self.shutdown, self.active):
                continue
            cycle_started = time.perf_counter()
            outcome = "error"
            try:
                command = self._record_command()
                if not self.active.is_set() or self.shutdown.is_set():
                    outcome = "cancelled"
                    continue
                if not command:
                    outcome = "no-speech"
                    continue
                self._set_status("thinking")
                started = time.perf_counter()
                try:
                    answer = self.brain.respond(command)
                    route = self.brain.last_route
                    cue = self.brain.last_cue
                except Exception:
                    self.log.exception("Ошибка при обращении к модели.")
                    answer = "Не удалось обработать запрос. Проверьте журнал NEXUS."
                    route, cue = "error", None
                self.log.info("Brain route=%s elapsed_ms=%.1f", route, (time.perf_counter() - started) * 1000)
                self.events.put(("turn", ("assistant", answer)))
                spoken = self._speak_response(answer, local=route != "gemini", cue=cue)
                outcome = "ok" if spoken else "audio-interrupted"
            except SpeechServiceUnavailable as error:
                outcome = "stt-unavailable"
                self.log.warning("%s", error)
                self.events.put(("turn", ("assistant", str(error))))
            except Exception:
                self.log.exception("Ошибка цикла команды.")
            finally:
                self.log.info("[CYCLE END] outcome=%s elapsed_ms=%.1f",
                              outcome, (time.perf_counter() - cycle_started) * 1000)

    def run(self) -> None:
        self.window.after(0, self._poll)
        self.worker.start()
        self.tray_worker.start()
        self.log.info("Окно NEXUS открыто.")
        try:
            self.window.mainloop()
        finally:
            self.shutdown.set()
            self.active.clear()
            if self.speaker is not None:
                self.speaker.stop()
            if self.icon is not None and self.tray_ready.is_set():
                self.icon.stop()
            self.worker.join(timeout=1)
            self.window.destroy()
            self.log.info("NEXUS завершил работу.")


if __name__ == "__main__":
    events = SimpleQueue()
    logger = configure_logging(events)
    try:
        NexusApp(logger, events).run()
    except Exception:
        logger.exception("Не удалось открыть NEXUS.")

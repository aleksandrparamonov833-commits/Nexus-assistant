"""Background index of installed Windows programs."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
import winreg
from collections.abc import Iterator
from pathlib import Path
from threading import Thread

from config import APP_DIR

logger = logging.getLogger("nexus.apps")
REGISTRY_APP_PATHS = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
SKIP_DIRECTORIES = {
    "cache", "caches", "code cache", "gpucache", "temp", "tmp", "node_modules",
    "packages", "package cache", "user data", "webcache", "crashpad", "crashreports",
}


def app_name(name: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", name.casefold().replace("ё", "е")))


def _directories(*variables: str) -> Iterator[Path]:
    for variable in variables:
        if value := os.environ.get(variable):
            yield Path(value)


def _shortcut_directories() -> Iterator[Path]:
    for folder in _directories("APPDATA", "ProgramData"):
        yield folder / "Microsoft/Windows/Start Menu/Programs"
    from skills.files_and_clipboard import _desktop_folder

    try:
        yield _desktop_folder()
    except FileNotFoundError:
        pass
    for folder in _directories("PUBLIC"):
        yield folder / "Desktop"


def _scan_files(root: Path, *, shortcuts_only: bool) -> Iterator[tuple[str, str]]:
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(name for name in dirs
                         if name.casefold() not in SKIP_DIRECTORIES
                         and not name.startswith(".")
                         and not os.path.isjunction(os.path.join(folder, name)))
        for file in sorted(files):
            stem, suffix = os.path.splitext(file)
            if suffix.casefold() != ".lnk":
                if shortcuts_only or suffix.casefold() != ".exe":
                    continue
                if re.match(r"^(?:unins|uninstall|update|setup|crash|repair|helper|install)", stem, re.I):
                    continue
            if key := app_name(stem):
                yield key, os.path.join(folder, file)


def _registry_entries() -> Iterator[tuple[str, str]]:
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, REGISTRY_APP_PATHS, 0, winreg.KEY_READ | view) as root:
                    count = winreg.QueryInfoKey(root)[0]
                    for index in range(count):
                        try:
                            name = winreg.EnumKey(root, index)
                            with winreg.OpenKey(root, name) as item:
                                value, _ = winreg.QueryValueEx(item, "")
                        except OSError:
                            continue
                        if isinstance(value, str):
                            path = os.path.expandvars(value.strip().strip('"'))
                            if os.path.isabs(path) and Path(path).suffix.casefold() == ".exe":
                                yield app_name(Path(name).stem), path
            except OSError:
                continue


class AppIndex:
    def __init__(self, cache: Path = APP_DIR / "app_index.json") -> None:
        self.cache = cache
        self._entries: dict[str, tuple[str, ...]] = {}

    def find(self, label: str) -> tuple[str, ...]:
        return self._entries.get(app_name(label), ())

    def start(self) -> Thread:
        worker = Thread(target=self.refresh, name="nexus-app-index", daemon=True)
        worker.start()
        return worker

    def refresh(self) -> None:
        started = time.perf_counter()
        try:
            cached = json.loads(self.cache.read_text(encoding="utf-8"))
            if isinstance(cached, dict):
                self._entries = {
                    name: tuple(path for path in paths[:4] if isinstance(path, str)
                                and os.path.isabs(path)
                                and Path(path).suffix.casefold() in {".exe", ".lnk"})
                    for name, paths in cached.items() if isinstance(paths, list)
                }
        except (OSError, ValueError):
            pass

        entries: dict[str, tuple[str, ...]] = {}

        def add(candidates: Iterator[tuple[str, str]]) -> None:
            for name, path in candidates:
                previous = entries.get(name, ())
                if len(previous) < 4 and path not in previous:
                    entries[name] = (*previous, path)

        for root in dict.fromkeys(_shortcut_directories()):
            add(_scan_files(root, shortcuts_only=True))
        add(_registry_entries())
        # Publish shortcuts and App Paths while the slower installation scan continues.
        self._entries = self._entries | entries
        roots = _directories("APPDATA", "LOCALAPPDATA", "ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")
        for root in dict.fromkeys(roots):
            add(_scan_files(root, shortcuts_only=False))
        self._entries = entries

        pending = None
        try:
            self.cache.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.cache.parent,
                                             delete=False) as file:
                pending = Path(file.name)
                json.dump(entries, file, ensure_ascii=False, separators=(",", ":"))
            pending.replace(self.cache)
        except OSError:
            logger.warning("Could not save Windows app index.", exc_info=True)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
        logger.info("App index entries=%d scan_ms=%.1f", len(entries), (time.perf_counter() - started) * 1000)


APP_INDEX = AppIndex()

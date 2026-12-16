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
from configparser import ConfigParser, Error as ConfigError
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from config import APP_DIR

logger = logging.getLogger("nexus.apps")
REGISTRY_APP_PATHS = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
APP_PROTOCOLS = {"telegram": "tg://", "steam": "steam://open/main"}
TELEGRAM_STORE_URI = (
    "shell:AppsFolder\\TelegramMessengerLLP.TelegramDesktop_t4vj0pshhgkwm!Telegram.TelegramDesktop.Store"
)
CACHE_VERSION = 2
FILE_PRIORITY = {".exe": 0, ".lnk": 1, ".url": 2}
SKIP_DIRECTORIES = {
    "cache", "caches", "code cache", "gpucache", "temp", "tmp", "node_modules",
    "packages", "package cache", "user data", "webcache", "crashpad", "crashreports", "recent",
}


def app_name(name: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", name.casefold().replace("ё", "е")))


def target_priority(target: str) -> int:
    return FILE_PRIORITY.get(Path(target).suffix.casefold(), 3)


def _registered_protocol(url: str) -> bool:
    if url not in APP_PROTOCOLS.values():
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, urlsplit(url).scheme) as key:
            winreg.QueryValueEx(key, "URL Protocol")
        return True
    except OSError:
        return False


def _telegram_store_item():
    from win32com.client import Dispatch

    folder = Dispatch("Shell.Application").NameSpace("shell:AppsFolder")
    return folder.ParseName(TELEGRAM_STORE_URI.split("\\", 1)[1]) if folder is not None else None


def _telegram_store_available() -> bool:
    import pythoncom

    pythoncom.CoInitialize()
    try:
        return _telegram_store_item() is not None
    except (OSError, pythoncom.com_error):
        return False
    finally:
        pythoncom.CoUninitialize()


def launch_telegram_store() -> None:
    import pythoncom

    pythoncom.CoInitialize()
    item = None
    try:
        item = _telegram_store_item()
        if item is None:
            raise FileNotFoundError("Telegram Desktop from Microsoft Store is not installed.")
        item.InvokeVerb("open")
    except pythoncom.com_error as error:
        raise OSError("Windows could not activate Telegram Desktop from Microsoft Store.") from error
    finally:
        del item
        pythoncom.CoUninitialize()


def _exe_shortcut(path: str) -> bool:
    import pythoncom
    from win32com.client import Dispatch

    pythoncom.CoInitialize()
    shortcut = None
    try:
        shortcut = Dispatch("WScript.Shell").CreateShortcut(path)
        target = os.path.expandvars(shortcut.TargetPath)
        if Path(target).name.casefold() == "explorer.exe" and shortcut.Arguments.strip():
            return False
        return bool(target and os.path.isabs(target) and not os.path.isdir(target)
                    and Path(target).suffix.casefold() == ".exe" and os.path.isfile(target))
    except (OSError, pythoncom.com_error):
        return False
    finally:
        del shortcut
        pythoncom.CoUninitialize()


def _internet_shortcut(path: str) -> bool:
    try:
        content = Path(path).read_bytes()
        encoding = "utf-16" if content.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        parser = ConfigParser(interpolation=None)
        parser.read_string(content.decode(encoding, errors="replace"))
        url = parser.get("InternetShortcut", "URL", fallback="").strip()
        parsed = urlsplit(url)
        return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)) or _registered_protocol(url)
    except (OSError, ValueError, ConfigError):
        return False


def launch_kind(target: str) -> str | None:
    """Validate the item and its destination before handing it to Windows."""
    if target == TELEGRAM_STORE_URI:
        return "store" if _telegram_store_available() else None
    if _registered_protocol(target):
        return "uri"
    if not os.path.isabs(target) or os.path.isdir(target) or not os.path.isfile(target):
        return None
    suffix = Path(target).suffix.casefold()
    if suffix == ".exe":
        return "exe"
    if suffix == ".lnk" and _exe_shortcut(target):
        return "shortcut"
    if suffix == ".url" and _internet_shortcut(target):
        return "shortcut"
    return None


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
            if suffix.casefold() not in {".lnk", ".url"}:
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
            if isinstance(cached, dict) and cached.get("version") == CACHE_VERSION:
                self._entries = {
                    name: tuple(path for path in paths[:4] if isinstance(path, str)
                                and (path in (*APP_PROTOCOLS.values(), TELEGRAM_STORE_URI) or (
                                    os.path.isabs(path) and Path(path).suffix.casefold() in FILE_PRIORITY
                                    and not os.path.isdir(path) and os.path.isfile(path))))
                    for name, paths in cached.get("entries", {}).items() if isinstance(paths, list)
                }
        except (OSError, ValueError, AttributeError):
            pass

        entries: dict[str, tuple[str, ...]] = {}

        def add(candidates: Iterator[tuple[str, str]]) -> None:
            for name, path in candidates:
                previous = entries.get(name, ())
                if path not in previous and launch_kind(path):
                    entries[name] = tuple(sorted((*previous, path), key=target_priority)[:4])

        for root in dict.fromkeys(_shortcut_directories()):
            add(_scan_files(root, shortcuts_only=True))
        add(_registry_entries())
        add(iter(APP_PROTOCOLS.items()))
        add(iter((("telegram", TELEGRAM_STORE_URI),)))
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
                json.dump({"version": CACHE_VERSION, "entries": entries}, file,
                          ensure_ascii=False, separators=(",", ":"))
            pending.replace(self.cache)
        except OSError:
            logger.warning("Could not save Windows app index.", exc_info=True)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
        logger.info("App index entries=%d scan_ms=%.1f", len(entries), (time.perf_counter() - started) * 1000)


APP_INDEX = AppIndex()

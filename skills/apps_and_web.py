"""Windows app launching, browser actions, window close, and media keys."""
from __future__ import annotations

import ctypes
import logging
import os
import re
import shutil
import subprocess
import webbrowser
import winreg
from pathlib import Path
from urllib.parse import quote, urlsplit

from config import APP_PATHS
from skills.app_launcher import (
    APP_INDEX, APP_PROTOCOLS, TELEGRAM_STORE_URI, app_name, launch_kind, launch_telegram_store, target_priority,
)

logger = logging.getLogger("nexus.apps")

KEYEVENTF_KEYUP = 0x0002
VK_MENU = 0x12
VK_F4 = 0x73
MEDIA_KEYS = {
    "play_pause": 0xB3,
    "next": 0xB0,
    "previous": 0xB1,
}

APP_ALIASES = {
    "chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "firefox": "Mozilla Firefox",
    "brave": "Brave",
    "opera": "Opera",
    "steam": "Steam",
    "discord": "Discord",
    "capcut": "CapCut",
    "telegram": "Telegram",
    "vscode": "Visual Studio Code",
    "explorer": "Проводник",
    "terminal": "Терминал Windows",
    "notepad": "Блокнот",
    "calculator": "Калькулятор",
}

APP_NAMES = {
    "chrome": ("хром", "гугл хром", "google chrome"),
    "edge": ("эдж", "microsoft edge"),
    "firefox": ("файрфокс", "mozilla firefox"),
    "brave": ("брейв", "brave browser"),
    "opera": ("опера", "opera browser"),
    "telegram": ("телеграм", "телеграмм", "telegram desktop"),
    "vscode": ("vs code", "visual studio code", "код", "вс код"),
    "steam": ("стим",),
    "discord": ("дискорд",),
    "capcut": ("капкут", "капукат", "кап кат"),
    "explorer": ("windows explorer", "file explorer"),
    "terminal": ("windows terminal", "терминал"),
    "notepad": ("notepad",),
    "calculator": ("calculator",),
}
APP_EXECUTABLES = {
    "chrome": "chrome.exe", "edge": "msedge.exe", "firefox": "firefox.exe",
    "brave": "brave.exe", "opera": "opera.exe", "telegram": "Telegram.exe",
    "vscode": "Code.exe", "steam": "steam.exe", "explorer": "explorer.exe",
    "terminal": "wt.exe", "notepad": "notepad.exe", "calculator": "calc.exe",
    "discord": "Discord.exe", "capcut": "CapCut.exe",
}
INSTALL_PATHS = {
    "chrome": ("Google/Chrome/Application/chrome.exe",),
    "edge": ("Microsoft/Edge/Application/msedge.exe",),
    "firefox": ("Mozilla Firefox/firefox.exe",),
    "brave": ("BraveSoftware/Brave-Browser/Application/brave.exe",),
    "opera": ("Opera/launcher.exe", "Opera GX/launcher.exe"),
    "telegram": ("Telegram Desktop/Telegram.exe", "Telegram/Telegram.exe"),
    "vscode": ("Microsoft VS Code/Code.exe", "VS Code/Code.exe"),
    "steam": ("Steam/steam.exe",),
    "discord": ("Discord/Discord.exe",),
    "capcut": ("CapCut/CapCut.exe", "CapCut/Apps/CapCut.exe"),
}

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "open_app",
        "description": "Открыть установленное приложение Windows по названию, например Telegram, VS Code, Steam, Chrome, Firefox или Проводник.",
        "parameters": {"type": "object", "properties": {
            "app": {"type": "string", "description": "Только название приложения, без пути, аргументов и URL."}
        }, "required": ["app"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "close_active_window",
        "description": "Закрыть активное окно сочетанием Alt+F4. Не завершает NEXUS и окна терминалов.",
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "search_web",
        "description": "Найти информацию через Google и открыть результаты в браузере по умолчанию.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Текст поискового запроса."}
        }, "required": ["query"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "open_website",
        "description": "Открыть конкретный сайт по HTTP или HTTPS в браузере по умолчанию.",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "Полный адрес или доменное имя."}
        }, "required": ["url"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "control_media",
        "description": "Управлять воспроизведением медиа Windows: пауза/плей, следующий или предыдущий трек.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": list(MEDIA_KEYS), "description": "Действие с медиа."}
        }, "required": ["action"], "additionalProperties": False}}},
]

def _configured_path(value: str) -> str | None:
    path = os.path.expandvars(os.path.expanduser(value.strip().strip('"')))
    if os.path.isabs(path) and os.path.isfile(path):
        return path
    if path and Path(path).name == path:
        return shutil.which(path)
    return None


def _registry_paths(executable: str):
    key_name = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{executable}"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (0, winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(root, key_name, 0, winreg.KEY_READ | view) as key:
                    value, _ = winreg.QueryValueEx(key, "")
            except OSError:
                continue
            if isinstance(value, str):
                path = _configured_path(value)
                if path:
                    yield path


def _standard_paths(app: str):
    local = os.environ.get("LOCALAPPDATA")
    roots = ([Path(local) / "Programs", Path(local)] if local else []) + [
        Path(os.environ[name]) for name in
        ("APPDATA", "ProgramW6432", "ProgramFiles", "ProgramFiles(x86)") if os.environ.get(name)
    ]
    for root in dict.fromkeys(roots):
        for relative_path in INSTALL_PATHS.get(app, ()):
            candidate = root / relative_path
            if candidate.is_file():
                yield str(candidate)


def _start_menu_shortcuts(names: set[str]):
    for variable in ("APPDATA", "ProgramData"):
        folder = os.environ.get(variable)
        if not folder:
            continue
        programs = Path(folder) / "Microsoft/Windows/Start Menu/Programs"
        for extension in ("*.lnk", "*.url"):
            for shortcut in sorted(programs.rglob(extension)):
                if app_name(shortcut.stem) in names and shortcut.is_file():
                    yield str(shortcut)


def _app_targets(app: str, names: set[str]):
    if app == "telegram" and (roaming := os.environ.get("APPDATA")):
        yield str(Path(roaming) / "Telegram Desktop" / "Telegram.exe")
    configured = _configured_path(APP_PATHS.get(app, ""))
    if configured:
        yield configured
    indexed = sorted(
        (target for name in sorted(names) for target in APP_INDEX.find(name)), key=target_priority,
    )
    yield from (target for target in indexed if target_priority(target) == 0)
    executable = APP_EXECUTABLES.get(app)
    if executable:
        yield from _registry_paths(executable)
        if path := shutil.which(executable):
            yield path
    yield from _standard_paths(app)
    yield from (target for target in indexed if target_priority(target) in {1, 2})
    yield from _start_menu_shortcuts(names)
    if app == "telegram":
        yield TELEGRAM_STORE_URI
    uri = APP_PROTOCOLS.get(app)
    if uri:
        yield uri


def open_app(app: str) -> dict[str, object]:
    label = app.strip()
    if not label or len(label) > 100 or re.search(r'[/\\:"<>|\x00-\x1f]', label):
        return {"ok": False, "message": "Укажите название приложения Windows."}
    requested = app_name(label)
    app = next((
        key for key, name in APP_ALIASES.items()
        if requested in {app_name(value) for value in (key, name, *APP_NAMES.get(key, ()))}
    ), requested)
    label = APP_ALIASES.get(app, label)
    names = {app_name(value) for value in (label, app, *APP_NAMES.get(app, ()))}
    seen = set()
    attempted = False
    for target in _app_targets(app, names):
        key = target.casefold()
        if key in seen:
            continue
        seen.add(key)
        kind = launch_kind(target)
        if kind is None:
            continue
        attempted = True
        try:
            if kind == "store":
                launch_telegram_store()
            elif kind != "exe":
                os.startfile(target)
            else:
                subprocess.Popen([target], close_fds=True)
        except OSError as error:
            logger.info("Could not launch %r from %r: %s", label, target, error)
        else:
            logger.info("App %r launched from %r", label, target)
            return {"ok": True, "message": f"Запускаю {label}."}
    if attempted:
        return {"ok": False, "message": f"Windows не удалось запустить {label}."}
    return {"ok": False, "message": f"Приложение {label} не найдено в Windows."}

def close_active_window() -> dict[str, object]:
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return {"ok": False, "message": "Активное окно не найдено."}
    title_buffer = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
    title = title_buffer.value.lower()
    process_id = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
    protected = ("nexus", "terminal", "powershell", "command prompt", "командная строка", "cmd")
    if process_id.value == os.getpid() or any(part in title for part in protected):
        return {"ok": False, "message": "Активное окно терминала NEXUS защищено от закрытия."}
    user32.keybd_event(VK_MENU, 0, 0, 0)
    user32.keybd_event(VK_F4, 0, 0, 0)
    user32.keybd_event(VK_F4, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    return {"ok": True, "message": "Комбинация закрытия отправлена активному окну."}

def search_web(query: str) -> dict[str, object]:
    query = query.strip()
    if not query:
        raise ValueError("Поисковый запрос пуст.")
    webbrowser.open("https://www.google.com/search?q=" + quote(query))
    return {"ok": True, "message": f"Открыт поиск Google: {query}."}

def open_website(url: str) -> dict[str, object]:
    candidate = url.strip()
    if not candidate:
        raise ValueError("Адрес сайта пуст.")
    if "://" not in candidate:
        candidate = "https://" + candidate
    parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Разрешены только корректные адреса HTTP или HTTPS.")
    webbrowser.open(candidate)
    return {"ok": True, "message": f"Открыт сайт {parsed.hostname}."}

def control_media(action: str) -> dict[str, object]:
    if action not in MEDIA_KEYS:
        raise ValueError("Допустимые действия: play_pause, next, previous.")
    user32 = ctypes.windll.user32
    key = MEDIA_KEYS[action]
    user32.keybd_event(key, 0, 0, 0)
    user32.keybd_event(key, 0, KEYEVENTF_KEYUP, 0)
    labels = {"play_pause": "воспроизведение переключено", "next": "переключён следующий трек", "previous": "переключён предыдущий трек"}
    return {"ok": True, "message": labels[action]}

TOOL_FUNCTIONS = {
    "open_app": open_app,
    "close_active_window": close_active_window,
    "search_web": search_web,
    "open_website": open_website,
    "control_media": control_media,
}

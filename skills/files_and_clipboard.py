"""Read the Windows clipboard and create plain-text desktop notes."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
import winreg

import pyperclip

MAX_CLIPBOARD_CHARS = 7000
MAX_NOTE_CHARS = 20000

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "read_clipboard",
        "description": "Прочитать скопированный текст для чтения, перевода или объяснения. Содержимое буфера будет передано настроенной LLM-службе.",
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "create_desktop_note",
        "description": "Создать текстовую заметку в папке Рабочий стол Windows.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "Короткое имя заметки."},
            "text": {"type": "string", "description": "Текст заметки."}
        }, "required": ["title", "text"], "additionalProperties": False}}},
]

def read_clipboard() -> dict[str, object]:
    text = pyperclip.paste()
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "message": "В буфере обмена нет текста."}
    truncated = len(text) > MAX_CLIPBOARD_CHARS
    return {
        "ok": True,
        "text": text[:MAX_CLIPBOARD_CHARS],
        "truncated": truncated,
        "message": "Скопированный текст передан для обработки." if not truncated else "Текст обрезан до безопасного лимита длины.",
    }

def _desktop_folder() -> Path:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            desktop, _kind = winreg.QueryValueEx(key, "Desktop")
        folder = Path(__import__("os").path.expandvars(desktop))
    except OSError:
        folder = Path.home() / "Desktop"
    if not folder.is_dir():
        raise FileNotFoundError(f"Не найдена папка Рабочий стол: {folder}")
    return folder

def create_desktop_note(title: str, text: str) -> dict[str, object]:
    title = title.strip()
    text = text.strip()
    if not title or not text:
        raise ValueError("Для заметки нужны название и текст.")
    if len(text) > MAX_NOTE_CHARS:
        raise ValueError(f"Текст заметки превышает лимит {MAX_NOTE_CHARS} символов.")
    safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .")[:80]
    if not safe_title:
        safe_title = "NEXUS_Заметка"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    destination = _desktop_folder() / f"{safe_title}_{stamp}.txt"
    destination.write_text(text + "\n", encoding="utf-8")
    return {"ok": True, "path": str(destination), "message": f"Заметка сохранена на Рабочем столе: {destination.name}."}

TOOL_FUNCTIONS = {
    "read_clipboard": read_clipboard,
    "create_desktop_note": create_desktop_note,
}

"""Windows 11 system volume, brightness, power, battery, and usage tools."""
from __future__ import annotations

import ctypes
import subprocess
from collections.abc import Callable
from datetime import datetime
from typing import Any

import psutil
from pycaw.pycaw import AudioUtilities

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "set_volume",
        "description": "Установить системную громкость Windows в процентах от 0 до 100.",
        "parameters": {"type": "object", "properties": {
            "percent": {"type": "integer", "minimum": 0, "maximum": 100}
        }, "required": ["percent"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "adjust_volume",
        "description": "Изменить системную громкость на указанное число процентных пунктов. Допускается отрицательное значение.",
        "parameters": {"type": "object", "properties": {
            "delta": {"type": "integer", "minimum": -100, "maximum": 100}
        }, "required": ["delta"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "set_mute",
        "description": "Включить или выключить mute системной громкости.",
        "parameters": {"type": "object", "properties": {
            "muted": {"type": "boolean"}
        }, "required": ["muted"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "set_brightness",
        "description": "Установить яркость экрана Windows в процентах от 0 до 100.",
        "parameters": {"type": "object", "properties": {
            "percent": {"type": "integer", "minimum": 0, "maximum": 100},
            "display": {"type": "integer", "minimum": 0, "description": "Индекс дисплея, необязательно; по умолчанию 0."}
        }, "required": ["percent"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "lock_screen",
        "description": "Немедленно заблокировать рабочую сессию Windows.",
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "power_action",
        "description": "Перевести компьютер в спящий режим или запланировать выключение. Пользователь должен подтвердить действие.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["sleep", "shutdown"]}
        }, "required": ["action"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "get_system_status",
        "description": "Проверить заряд батареи, загрузку процессора и использование оперативной памяти.",
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}},
]

def _endpoint_volume() -> Any:
    speakers = AudioUtilities.GetSpeakers()
    if speakers is None:
        raise RuntimeError("Не найдено устройство вывода звука.")
    return speakers.EndpointVolume

def set_volume(percent: int) -> dict[str, Any]:
    percent = max(0, min(100, int(percent)))
    endpoint = _endpoint_volume()
    endpoint.SetMasterVolumeLevelScalar(percent / 100.0, None)
    actual = round(endpoint.GetMasterVolumeLevelScalar() * 100)
    return {"ok": True, "volume_percent": actual, "message": f"Громкость {actual}%."}

def adjust_volume(delta: int) -> dict[str, Any]:
    endpoint = _endpoint_volume()
    current = endpoint.GetMasterVolumeLevelScalar() * 100
    target = max(0, min(100, round(current + int(delta))))
    endpoint.SetMasterVolumeLevelScalar(target / 100.0, None)
    actual = round(endpoint.GetMasterVolumeLevelScalar() * 100)
    return {"ok": True, "volume_percent": actual, "message": f"Громкость {actual}%."}

def set_mute(muted: bool) -> dict[str, Any]:
    endpoint = _endpoint_volume()
    endpoint.SetMute(1 if muted else 0, None)
    actual = bool(endpoint.GetMute())
    return {"ok": True, "muted": actual, "message": "Звук выключен." if actual else "Звук включён."}

def set_brightness(percent: int, display: int = 0) -> dict[str, Any]:
    import screen_brightness_control as sbc

    percent = max(0, min(100, int(percent)))
    result = sbc.set_brightness(percent, display=int(display))
    return {"ok": True, "brightness_percent": percent, "display": int(display), "result": str(result),
            "message": f"Яркость {percent}%."}

def lock_screen() -> dict[str, Any]:
    if not ctypes.windll.user32.LockWorkStation():
        raise ctypes.WinError()
    return {"ok": True, "message": "Рабочая сессия заблокирована."}

def power_action(action: str, *, confirm: Callable[[str], bool] | None = None) -> dict[str, Any]:
    labels = {"sleep": "перевод компьютера в спящий режим", "shutdown": "выключение компьютера"}
    if action not in labels:
        raise ValueError("Допустимые действия: sleep или shutdown.")
    prompt = f"Подтвердите {labels[action]}"
    confirmed = confirm(prompt + ".") if confirm else input(prompt + ", введя ДА: ").strip().casefold() == "да"
    if not confirmed:
        return {"ok": False, "cancelled": True, "message": "Действие отменено пользователем."}

    if action == "sleep":
        succeeded = ctypes.windll.powrprof.SetSuspendState(False, False, False)
        if not succeeded:
            raise ctypes.WinError()
        return {"ok": True, "message": "Компьютер переводится в спящий режим."}

    subprocess.run(
        ["shutdown.exe", "/s", "/t", "60"], check=True, capture_output=True,
        text=True, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return {
        "ok": True,
        "message": "Выключение запланировано через 60 секунд. Для отмены запустите shutdown /a.",
    }

def _battery_info() -> dict[str, Any] | None:
    battery = psutil.sensors_battery()
    return None if battery is None else {
        "percent": round(battery.percent),
        "plugged_in": battery.power_plugged,
        "seconds_left": battery.secsleft if battery.secsleft >= 0 else None,
    }
def battery_status() -> dict[str, Any]:
    battery = _battery_info()
    if battery is None:
        return {"ok": False, "message": "Батарея не обнаружена."}
    return {"ok": True, "message": f"Заряд батареи {battery['percent']}%."}


def current_time() -> dict[str, Any]:
    return {"ok": True, "message": f"Сейчас {datetime.now():%H:%M}."}


def adjust_brightness(delta: int) -> dict[str, Any]:
    import screen_brightness_control as sbc

    return set_brightness(sbc.get_brightness(display=0)[0] + delta)


def get_system_status() -> dict[str, Any]:
    memory = psutil.virtual_memory()
    return {
        "ok": True,
        "battery": _battery_info(),
        "cpu_percent": psutil.cpu_percent(interval=0.4),
        "memory_percent": memory.percent,
        "memory_used_gb": round(memory.used / (1024 ** 3), 1),
        "memory_total_gb": round(memory.total / (1024 ** 3), 1),
    }

TOOL_FUNCTIONS = {
    "set_volume": set_volume,
    "adjust_volume": adjust_volume,
    "set_mute": set_mute,
    "set_brightness": set_brightness,
    "lock_screen": lock_screen,
    "power_action": power_action,
    "get_system_status": get_system_status,
}

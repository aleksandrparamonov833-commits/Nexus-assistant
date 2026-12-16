"""Basic desktop information tools."""
from __future__ import annotations
from datetime import datetime

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "get_current_time",
        "description": "Получить текущую дату и время на этом ноутбуке.",
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}},
]

def get_current_time() -> dict[str, object]:
    return {"ok": True, "datetime": datetime.now().astimezone().isoformat(timespec="minutes")}

TOOL_FUNCTIONS = {"get_current_time": get_current_time}

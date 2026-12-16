"""Discover OpenAI-compatible function tools from sibling skill modules."""
from __future__ import annotations

from importlib import import_module
from pkgutil import iter_modules
from typing import Any, Callable

def load_tools() -> tuple[list[dict[str, Any]], dict[str, Callable[..., Any]]]:
    """Load TOOL_SCHEMAS and TOOL_FUNCTIONS exported by modules in skills/."""
    schemas: list[dict[str, Any]] = []
    functions: dict[str, Callable[..., Any]] = {}
    for module_info in iter_modules(__path__):
        if module_info.name.startswith("_"):
            continue
        module = import_module(f"{__name__}.{module_info.name}")
        module_schemas = getattr(module, "TOOL_SCHEMAS", [])
        module_functions = getattr(module, "TOOL_FUNCTIONS", {})
        for schema in module_schemas:
            name = schema.get("function", {}).get("name")
            if not name or name not in module_functions:
                raise ValueError(
                    f"Skill {module_info.name} defines a tool without a matching function: {name}"
                )
            if name in functions:
                raise ValueError(f"Duplicate skill tool name: {name}")
            schemas.append(schema)
            functions[name] = module_functions[name]
    return schemas, functions

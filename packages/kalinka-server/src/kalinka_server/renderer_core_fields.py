"""Core-owned settings, in the wire format of a renderer's own."""

from __future__ import annotations

from typing import Any, Awaitable, Mapping, Protocol


def enum_field(
    path: str,
    title: str,
    description: str,
    value: str,
    default: str,
    options: list[dict],
    read_only: bool = False,
    help_details: str = "",
    apply: str = "instant",
) -> dict:
    if read_only:
        # The page shows a read-only field as its value, not as a chosen option.
        value = next(
            (option["label"] for option in options if option["value"] == value),
            value,
        )
    return {
        "path": path,
        "title": title,
        "description": description,
        "help_details": help_details,
        "type": "enum",
        "value": value,
        "default": default,
        "options": options,
        "apply": apply,
        "read_only": read_only,
        "importance": "simple",
        "range": None,
        "unit": "",
        "widget": "",
    }


def outcome(path: str, applied: bool, value: str, error: str = "") -> dict:
    """``value`` is the one in effect afterwards."""
    return {"path": path, "applied": applied, "value": value, "error": error}


class CoreSection(Protocol):
    """A Core-owned section of a renderer's settings page."""

    def owns(self, path: str) -> bool: ...

    def section(self, renderer_id: str) -> dict: ...

    def replaces(self, renderer_id: str) -> frozenset[str]:
        """The renderer's own settings that this section stands in for."""
        ...

    def apply(
        self, renderer_id: str, changes: Mapping[str, Any]
    ) -> Awaitable[list[dict]]: ...

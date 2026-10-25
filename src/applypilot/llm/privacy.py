"""Check outgoing text for values that must never leave the machine. Reports the key NAME only."""

from __future__ import annotations

from collections.abc import Mapping


def find_protected(text: str, protected: Mapping[str, str]) -> str | None:
    """Name of the first protected value found in `text` (case-insensitive), else None.
    Values shorter than 4 characters are ignored (too common to mean anything)."""
    low = text.lower()
    for name, value in protected.items():
        if len(value.strip()) >= 4 and value.lower() in low:
            return name
    return None

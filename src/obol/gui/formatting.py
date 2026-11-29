"""Small display formatting helpers shared by the main window modules."""

from __future__ import annotations


def _format_timestamp(iso_str: str) -> str:
    if not iso_str:
        return "—"
    return iso_str.replace("T", " ")[:16]


def _format_size(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes} B"

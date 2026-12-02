"""Zero-dependency monochrome SVG icon generator and cache for Obol PySide6 GUI."""

from __future__ import annotations

import atexit
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import QSize
from PySide6.QtGui import QIcon

from obol.gui.tokens import TEXT_DISABLED, TEXT_MUTED, TEXT_SECONDARY

if TYPE_CHECKING:
    from obol.core.models import SoftwareProfile

APP_ICON_SENTINEL = "@app"

_ICON_CACHE_DIR: Optional[Path] = None
_SVG_PATH_CACHE: dict[tuple[str, str, int], str] = {}
_QICON_CACHE: dict[tuple[str, str, int, str, Optional[str]], QIcon] = {}


def _clear_icon_cache() -> None:
    """Clears cached QIcons before Shiboken tears down QApplication at interpreter exit."""
    _QICON_CACHE.clear()


atexit.register(_clear_icon_cache)

# Clean Lucide-style 24x24 stroke-2 SVG inner paths
_SVG_SHAPES: dict[str, str] = {
    "chevron_right": '<polyline points="9 18 15 12 9 6"></polyline>',
    "chevron_down": '<polyline points="6 9 12 15 18 9"></polyline>',
    "plus": '<line x1="12" y1="5" x2="12" y2="19"></line><line x1="5" y1="12" x2="19" y2="12"></line>',
    "refresh": (
        '<polyline points="23 4 23 10 17 10"></polyline>'
        '<polyline points="1 20 1 14 7 14"></polyline>'
        '<path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"></path>'
    ),
    "settings": (
        '<circle cx="12" cy="12" r="3"></circle>'
        '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06'
        'a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09'
        'A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06'
        'a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09'
        'A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06'
        'a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09'
        'a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06'
        'a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09'
        'a1.65 1.65 0 0 0-1.51 1z"></path>'
    ),
    "folder": (
        '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path>'
    ),
    "copy": (
        '<rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect>'
        '<path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>'
    ),
    "trash": (
        '<polyline points="3 6 5 6 21 6"></polyline>'
        '<path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>'
    ),
    "search": (
        '<circle cx="11" cy="11" r="8"></circle>'
        '<line x1="21" y1="21" x2="16.65" y2="16.65"></line>'
    ),
    "bolt": '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon>',
    "lock": (
        '<rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect>'
        '<path d="M7 11V7a5 5 0 0 1 10 0v4"></path>'
    ),
    "star": (
        '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 '
        '12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"></polygon>'
    ),
    "send": (
        '<line x1="22" y1="2" x2="11" y2="13"></line>'
        '<polygon points="22 2 15 22 11 13 2 9 22 2"></polygon>'
    ),
    "export": (
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>'
        '<polyline points="17 8 12 3 7 8"></polyline>'
        '<line x1="12" y1="3" x2="12" y2="15"></line>'
    ),
    "more_horiz": (
        '<circle cx="5" cy="12" r="1.6" fill="{color}" stroke="none"></circle>'
        '<circle cx="12" cy="12" r="1.6" fill="{color}" stroke="none"></circle>'
        '<circle cx="19" cy="12" r="1.6" fill="{color}" stroke="none"></circle>'
    ),
    "version_up": (
        '<circle cx="12" cy="12" r="10"></circle>'
        '<polyline points="16 12 12 8 8 12"></polyline>'
        '<line x1="12" y1="16" x2="12" y2="8"></line>'
    ),
    "ingest": (
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>'
        '<polyline points="7 10 12 15 17 10"></polyline>'
        '<line x1="12" y1="15" x2="12" y2="3"></line>'
    ),
    "publish": (
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>'
        '<polyline points="17 8 12 3 7 8"></polyline>'
        '<line x1="12" y1="3" x2="12" y2="15"></line>'
    ),
    "dcc_pull": (
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>'
        '<polyline points="17 7 7 17"></polyline>'
        '<polyline points="15 17 7 17 7 9"></polyline>'
    ),
    "keyboard": (
        '<rect x="2" y="4" width="20" height="16" rx="2" ry="2"></rect>'
        '<line x1="6" y1="8" x2="6.01" y2="8"></line>'
        '<line x1="10" y1="8" x2="10.01" y2="8"></line>'
        '<line x1="14" y1="8" x2="14.01" y2="8"></line>'
        '<line x1="18" y1="8" x2="18.01" y2="8"></line>'
        '<line x1="6" y1="12" x2="6.01" y2="12"></line>'
        '<line x1="10" y1="12" x2="10.01" y2="12"></line>'
        '<line x1="14" y1="12" x2="14.01" y2="12"></line>'
        '<line x1="18" y1="12" x2="18.01" y2="12"></line>'
        '<line x1="7" y1="16" x2="17" y2="16"></line>'
    ),
    "info": (
        '<circle cx="12" cy="12" r="10"></circle>'
        '<line x1="12" y1="16" x2="12" y2="12"></line>'
        '<line x1="12" y1="8" x2="12.01" y2="8"></line>'
    ),
    "check_circle": (
        '<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"></path>'
        '<polyline points="22 4 12 14.01 9 11.01"></polyline>'
    ),
    "x_circle": (
        '<circle cx="12" cy="12" r="10"></circle>'
        '<line x1="15" y1="9" x2="9" y2="15"></line>'
        '<line x1="9" y1="9" x2="15" y2="15"></line>'
    ),
    "check": '<polyline points="20 6 9 17 4 12"></polyline>',
    "warning": (
        '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path>'
        '<line x1="12" y1="9" x2="12" y2="13"></line>'
        '<line x1="12" y1="17" x2="12.01" y2="17"></line>'
    ),
    "sliders": (
        '<line x1="4" y1="21" x2="4" y2="14"></line><line x1="4" y1="10" x2="4" y2="3"></line>'
        '<line x1="12" y1="21" x2="12" y2="12"></line><line x1="12" y1="8" x2="12" y2="3"></line>'
        '<line x1="20" y1="21" x2="20" y2="16"></line><line x1="20" y1="12" x2="20" y2="3"></line>'
        '<line x1="1" y1="14" x2="7" y2="14"></line><line x1="9" y1="8" x2="15" y2="8"></line>'
        '<line x1="17" y1="16" x2="23" y2="16"></line>'
    ),
    "layers": (
        '<polygon points="12 2 2 7 12 12 22 7 12 2"></polygon>'
        '<polyline points="2 17 12 22 22 17"></polyline>'
        '<polyline points="2 12 12 17 22 12"></polyline>'
    ),
    "file_text": (
        '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>'
        '<polyline points="14 2 14 8 20 8"></polyline>'
        '<line x1="16" y1="13" x2="8" y2="13"></line>'
        '<line x1="16" y1="17" x2="8" y2="17"></line>'
    ),
    "database": (
        '<ellipse cx="12" cy="5" rx="9" ry="3"></ellipse>'
        '<path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"></path>'
        '<path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"></path>'
    ),
    "play": '<polygon points="5 3 19 12 5 21 5 3"></polygon>',
    "pause": (
        '<rect x="6" y="4" width="4" height="16"></rect>'
        '<rect x="14" y="4" width="4" height="16"></rect>'
    ),
    "eye": (
        '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"></path>'
        '<circle cx="12" cy="12" r="3"></circle>'
    ),
    "maximize": (
        '<polyline points="15 3 21 3 21 9"></polyline>'
        '<polyline points="9 21 3 21 3 15"></polyline>'
        '<line x1="21" y1="3" x2="14" y2="10"></line>'
        '<line x1="3" y1="21" x2="10" y2="14"></line>'
    ),
    "external_link": (
        '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path>'
        '<polyline points="15 3 21 3 21 9"></polyline>'
        '<line x1="10" y1="14" x2="21" y2="3"></line>'
    ),
    "clipboard": (
        '<path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"></path>'
        '<rect x="8" y="2" width="8" height="4" rx="1" ry="1"></rect>'
    ),
    "x": '<line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line>',
    "archive": (
        '<polyline points="21 8 21 21 3 21 3 8"></polyline>'
        '<rect x="1" y="3" width="22" height="5"></rect>'
        '<line x1="10" y1="12" x2="14" y2="12"></line>'
    ),
    "archive_restore": (
        '<polyline points="21 8 21 21 3 21 3 8"></polyline>'
        '<rect x="1" y="3" width="22" height="5"></rect>'
        '<polyline points="9 14 12 11 15 14"></polyline>'
        '<line x1="12" y1="11" x2="12" y2="18"></line>'
    ),
    "arrow_up": (
        '<line x1="12" y1="19" x2="12" y2="5"></line>'
        '<polyline points="5 12 12 5 19 12"></polyline>'
    ),
    "arrow_down": (
        '<line x1="12" y1="5" x2="12" y2="19"></line>'
        '<polyline points="19 12 12 19 5 12"></polyline>'
    ),
    "color_dot": '<circle cx="12" cy="12" r="5.5" fill="{color}" stroke="none"></circle>',
    # Media & Production Component Icons
    "music": (
        '<path d="M9 18V5l12-2v13"></path>'
        '<circle cx="6" cy="18" r="3"></circle>'
        '<circle cx="18" cy="16" r="3"></circle>'
    ),
    "audio_waveform": (
        '<path d="M2 12h2"></path>'
        '<path d="M6 8v8"></path>'
        '<path d="M10 4v16"></path>'
        '<path d="M14 7v10"></path>'
        '<path d="M18 9v6"></path>'
        '<path d="M22 12h-2"></path>'
    ),
    "mic": (
        '<path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"></path>'
        '<path d="M19 10v2a7 7 0 0 1-14 0v-2"></path>'
        '<line x1="12" y1="19" x2="12" y2="23"></line>'
        '<line x1="8" y1="23" x2="16" y2="23"></line>'
    ),
    "headphones": (
        '<path d="M3 18v-6a9 9 0 0 1 18 0v6"></path>'
        '<path d="M21 19a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3z"></path>'
        '<path d="M3 19a2 2 0 0 0 2 2h1a2 2 0 0 0 2-2v-3a2 2 0 0 0-2-2H3z"></path>'
    ),
    "volume": (
        '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"></polygon>'
        '<path d="M15.54 8.46a5 5 0 0 1 0 7.07"></path>'
        '<path d="M19.07 4.93a10 10 0 0 1 0 14.14"></path>'
    ),
    "film": (
        '<rect x="2" y="2" width="20" height="20" rx="2.18" ry="2.18"></rect>'
        '<line x1="7" y1="2" x2="7" y2="22"></line>'
        '<line x1="17" y1="2" x2="17" y2="22"></line>'
        '<line x1="2" y1="12" x2="22" y2="12"></line>'
        '<line x1="2" y1="7" x2="7" y2="7"></line>'
        '<line x1="2" y1="17" x2="7" y2="17"></line>'
        '<line x1="17" y1="17" x2="22" y2="17"></line>'
        '<line x1="17" y1="7" x2="22" y2="7"></line>'
    ),
    "video": (
        '<polygon points="23 7 16 12 23 17 23 7"></polygon>'
        '<rect x="1" y="5" width="15" height="14" rx="2" ry="2"></rect>'
    ),
    "clapperboard": (
        '<path d="M4 11v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8H4z"></path>'
        '<path d="M4 11V7a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v4"></path>'
        '<line x1="8" y1="5" x2="11" y2="11"></line>'
        '<line x1="14" y1="5" x2="17" y2="11"></line>'
    ),
    "camera": (
        '<path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"></path>'
        '<circle cx="12" cy="13" r="4"></circle>'
    ),
    "image": (
        '<rect x="3" y="3" width="18" height="18" rx="2" ry="2"></rect>'
        '<circle cx="8.5" cy="8.5" r="1.5"></circle>'
        '<polyline points="21 15 16 10 5 21"></polyline>'
    ),
    "palette": (
        '<circle cx="13.5" cy="6.5" r="1"></circle>'
        '<circle cx="17.5" cy="10.5" r="1"></circle>'
        '<circle cx="8.5" cy="7.5" r="1"></circle>'
        '<circle cx="6.5" cy="12.5" r="1"></circle>'
        '<path d="M12 2C6.5 2 2 6.5 2 12s4.5 10 10 10c.926 0 1.648-.746 1.648-1.688 '
        '0-.437-.18-.835-.437-1.125-.29-.289-.438-.652-.438-1.125a1.64 1.64 0 0 1 1.668-1.668h1.996'
        'c3.051 0 5.555-2.503 5.555-5.554C21.965 6.012 17.461 2 12 2z"></path>'
    ),
    "brush": (
        '<path d="M18.37 2.63L14 7l-1.59-1.59a2 2 0 0 0-2.82 0L8 7l9 9 1.59-1.59a2 2 0 0 0 0-2.82L17 10l4.37-4.37a2.12 2.12 0 1 0-3-3z"></path>'
        '<path d="M9 8c-2 3-4 3.5-7 4l8 10c2-1 6-5 6-7"></path>'
    ),
    "cube": (
        '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"></path>'
        '<polyline points="3.27 6.96 12 12.01 20.73 6.96"></polyline>'
        '<line x1="12" y1="22.08" x2="12" y2="12"></line>'
    ),
    "sparkles": (
        '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"></path>'
        '<path d="M5 3v4"></path><path d="M3 5h4"></path>'
        '<path d="M19 17v4"></path><path d="M17 19h4"></path>'
    ),
    "code": (
        '<polyline points="16 18 22 12 16 6"></polyline>'
        '<polyline points="8 6 2 12 8 18"></polyline>'
    ),
    "globe": (
        '<circle cx="12" cy="12" r="10"></circle>'
        '<line x1="2" y1="12" x2="22" y2="12"></line>'
        '<path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"></path>'
    ),
    "flag": (
        '<path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z"></path>'
        '<line x1="4" y1="22" x2="4" y2="15"></line>'
    ),
    "bookmark": (
        '<path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"></path>'
    ),
    "convert": (
        '<polyline points="17 1 21 5 17 9"></polyline>'
        '<path d="M3 11V9a4 4 0 0 1 4-4h14"></path>'
        '<polyline points="7 23 3 19 7 15"></polyline>'
        '<path d="M21 13v2a4 4 0 0 1-4 4H3"></path>'
    ),
    "activity": '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"></polyline>',
}

COMPONENT_ICON_CATALOG: list[tuple[str, str]] = [
    ("music", "Music"),
    ("audio_waveform", "Audio Waveform"),
    ("mic", "Vocals / Mic"),
    ("headphones", "Mix / Monitor"),
    ("volume", "SFX / Sound"),
    ("sliders", "Mixing / Controls"),
    ("film", "Film / Edit"),
    ("video", "Video"),
    ("clapperboard", "Scene / Shot"),
    ("camera", "Camera"),
    ("image", "Image / Still"),
    ("palette", "Color / Art"),
    ("brush", "Paint / 2D"),
    ("cube", "3D / Model"),
    ("sparkles", "VFX / FX"),
    ("layers", "Comp / Layers"),
    ("file_text", "Script / Notes"),
    ("code", "Code / Tool"),
    ("database", "Assets / Data"),
    ("folder", "Folder"),
    ("star", "Featured / Hero"),
    ("flag", "Milestone"),
    ("bolt", "FX / Action"),
    ("globe", "World / Env"),
    ("bookmark", "Reference"),
    ("archive", "Archive"),
]

COMPONENT_COLOR_PALETTE: list[tuple[str, str]] = [
    ("#ef4444", "Red"),
    ("#f97316", "Orange"),
    ("#f59e0b", "Amber"),
    ("#eab308", "Yellow"),
    ("#84cc16", "Lime"),
    ("#22c55e", "Green"),
    ("#10b981", "Emerald"),
    ("#14b8a6", "Teal"),
    ("#06b6d4", "Cyan"),
    ("#0ea5e9", "Sky"),
    ("#3b82f6", "Blue"),
    ("#6366f1", "Indigo"),
    ("#8b5cf6", "Violet"),
    ("#a855f7", "Purple"),
    ("#d946ef", "Fuchsia"),
    ("#ec4899", "Pink"),
]


def _ensure_icon_dir() -> Path:
    global _ICON_CACHE_DIR
    if _ICON_CACHE_DIR is None or not _ICON_CACHE_DIR.exists():
        _ICON_CACHE_DIR = Path(tempfile.gettempdir()) / "obol_gui_icons"
        _ICON_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return _ICON_CACHE_DIR


def get_svg_path(name: str, color: str = TEXT_SECONDARY, size: int = 16) -> str:
    """Returns a POSIX path to a cached monochrome SVG icon file for QSS/QIcon usage."""
    sz = max(8, int(size))
    key = (name, color, sz)
    cached = _SVG_PATH_CACHE.get(key)
    if cached and Path(cached).is_file():
        return cached

    shape = _SVG_SHAPES.get(name, _SVG_SHAPES["check"]).replace("{color}", color)
    safe_color = re.sub(r"[^a-zA-Z0-9]", "", color) or "default"
    icon_dir = _ensure_icon_dir()
    svg_file = icon_dir / f"{name}_{safe_color}_{sz}.svg"
    svg_markup = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{sz}" height="{sz}" viewBox="0 0 24 24" '
        f'fill="none" stroke="{color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        f"{shape}</svg>"
    )
    svg_file.write_text(svg_markup, encoding="utf-8")
    posix_path = svg_file.as_posix()
    _SVG_PATH_CACHE[key] = posix_path
    return posix_path


def get_icon(
    name: str,
    color: str = TEXT_SECONDARY,
    size: int = 16,
    disabled_color: str = TEXT_DISABLED,
    active_color: Optional[str] = None,
) -> QIcon:
    """Returns a cached multi-state QIcon backed by crisp monochrome SVGs."""
    sz = max(8, int(size))
    key = (name, color, sz, disabled_color, active_color)
    cached = _QICON_CACHE.get(key)
    if cached is not None:
        return cached
    qsize = QSize(sz, sz)
    icon = QIcon()
    icon.addFile(get_svg_path(name, color=color, size=sz), qsize, QIcon.Mode.Normal, QIcon.State.Off)
    icon.addFile(
        get_svg_path(name, color=disabled_color, size=sz),
        qsize,
        QIcon.Mode.Disabled,
        QIcon.State.Off,
    )
    if active_color:
        icon.addFile(
            get_svg_path(name, color=active_color, size=sz),
            qsize,
            QIcon.Mode.Active,
            QIcon.State.Off,
        )
    _QICON_CACHE[key] = icon
    return icon


def resolve_component_icon(
    icon_spec: str,
    color: str = "",
    *,
    is_group: bool = False,
    software_profile: Optional["SoftwareProfile"] = None,
    sample_file: Optional[Path] = None,
    project_root: Optional[Path] = None,
    size: int = 16,
) -> QIcon:
    """Resolves a QIcon for a component or group from a built-in key, '@app', custom file path, or colour."""
    spec = (icon_spec or "").strip()
    tint = (color or "").strip()

    if spec == APP_ICON_SENTINEL:
        from obol.gui.software_icons import resolve_software_icon

        app_icon = resolve_software_icon(software_profile, sample_file)
        if app_icon is not None:
            return app_icon
        return get_icon("layers", color=tint or TEXT_MUTED, size=size)

    if spec in _SVG_SHAPES:
        return get_icon(spec, color=tint or (TEXT_MUTED if is_group else TEXT_SECONDARY), size=size)

    if spec:
        from obol.gui.software_icons import icon_for_path

        cand = Path(spec).expanduser()
        if not cand.is_absolute() and project_root is not None:
            rel_cand = project_root / spec
            if rel_cand.exists():
                cand = rel_cand
        custom_icon = icon_for_path(cand)
        if custom_icon is not None:
            return custom_icon

    if tint:
        return get_icon("folder" if is_group else "color_dot", color=tint, size=size)

    if is_group:
        return get_icon("folder", color=TEXT_MUTED, size=size)
    return QIcon()

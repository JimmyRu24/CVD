"""Semantic foreground styles and terminal color detection."""

import os
import sys
from dataclasses import dataclass
from functools import lru_cache
from typing import Final

from textual.style import Style

from cvd.errors import ERROR_RGB


@dataclass(frozen=True, slots=True)
class Palette:
    text: Style
    secondary: Style
    active: Style
    divider: Style
    logo: Style
    glint: Style
    error: Style
    success: Style


DEFAULT: Final = Palette(
    text=Style.parse("#D4D4D4"),
    secondary=Style.parse("#808080"),
    active=Style.parse("bold #FFFFFF"),
    divider=Style.parse("#404040"),
    logo=Style.parse("#A0A0A0"),
    glint=Style.parse("#FFFFFF"),
    error=Style.parse("#" + bytes(ERROR_RGB).hex()),
    success=Style.parse("#FFFFFF"),
)
PLAIN: Final = Palette(
    text=Style(),
    secondary=Style(),
    active=Style(bold=True),
    divider=Style(),
    logo=Style(),
    glint=Style(),
    error=Style(bold=True),
    success=Style(bold=True),
)


@lru_cache(maxsize=256)
def logo_style(value: int) -> Style:
    return Style.parse("#" + f"{value:02x}" * 3)


def support_glyph() -> str:
    # The classic console cannot fall back to another font for U+2661 in Consolas.
    if (
        sys.platform == "win32"
        and sys.stdout
        and sys.stdout.isatty()
        and not os.getenv("WT_SESSION")
    ):
        return "♥"
    return "♡"


@lru_cache(maxsize=24)
def heart_style(step: int) -> Style:
    mix = step / 20
    rgb = bytes(round(160 + (v - 160) * mix) for v in (255, 64, 76))
    return Style.parse("#" + rgb.hex())


def _windows_background() -> int | None:
    """Read the current Win32 palette entry without changing console settings."""
    if sys.platform != "win32" or sys.stdout is None or not sys.stdout.isatty():
        return None

    import ctypes
    import msvcrt
    from ctypes import wintypes

    class BufferInfo(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.ULONG),
            ("dimensions", wintypes._COORD),
            ("cursor", wintypes._COORD),
            ("attributes", wintypes.WORD),
            ("window", wintypes.SMALL_RECT),
            ("maximum", wintypes._COORD),
            ("popup", wintypes.WORD),
            ("fullscreen", wintypes.BOOL),
            ("colors", wintypes.COLORREF * 16),
        ]

    try:
        info = BufferInfo()
        info.size = ctypes.sizeof(info)
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(sys.stdout.fileno()))
        if ctypes.windll.kernel32.GetConsoleScreenBufferInfoEx(handle, ctypes.byref(info)):
            return int(info.colors[(info.attributes >> 4) & 15])
    except (OSError, ValueError):
        return None
    return None


def light_background() -> bool:
    """Prefer an explicit terminal hint when the console palette is virtualized."""
    hint = os.environ.get("COLORFGBG", "").rsplit(";", 1)[-1]
    if hint.isdecimal() and len(hint) <= 3:
        index = int(hint)
        if index < 16:
            return index in {7, 9, 10, 11, 12, 13, 14, 15}
        if index >= 232:
            return index >= 244
        red, rest = divmod(index - 16, 36)
        green, blue = divmod(rest, 6)
        return 3 * red + 6 * green + blue >= 25

    color = _windows_background()
    if color is None:
        return False
    red, green, blue = color & 255, (color >> 8) & 255, (color >> 16) & 255
    return 3 * red + 6 * green + blue >= 1100


def terminal_palette(color_system: str | None, no_color: bool) -> Palette:
    if no_color or color_system not in {"truecolor", "256"} or light_background():
        return PLAIN
    return DEFAULT


@lru_cache(maxsize=1)
def cell_aspect() -> float:
    """Classic console reports pixel dimensions. ConPTY may report a virtual font."""
    if (
        sys.platform == "win32"
        and sys.stdout
        and sys.stdout.isatty()
        and not os.getenv("WT_SESSION")
    ):
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class Font(ctypes.Structure):
            _fields_ = [("index", wintypes.DWORD), ("size", wintypes._COORD)]

        try:
            font = Font()
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(sys.stdout.fileno()))
            if (
                ctypes.windll.kernel32.GetCurrentConsoleFont(handle, False, ctypes.byref(font))
                and font.size.Y
            ):
                ratio = font.size.X / font.size.Y
                if 0.35 <= ratio <= 0.85:
                    return float(ratio)
        except (OSError, ValueError):
            pass
    return 0.5

"""Explicit Windows actions. No clipboard access at startup."""

import ctypes
import os
import subprocess
from pathlib import Path

from cvd.media.ffmpeg import CONTAINERS
from cvd.media.models import Result

FileStamp = tuple[int, int, int, int]


def stamp(result: Result) -> FileStamp | None:
    path = result.path
    try:
        if (
            not path.is_absolute()
            or path.suffix[1:].lower() not in CONTAINERS
            or path.is_symlink()
            or not path.is_file()
        ):
            return None
        info = path.stat()
        if info.st_size != result.size or not info.st_size:
            return None
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    except OSError:
        return None


def explorer() -> Path:
    buffer = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.GetWindowsDirectoryW(buffer, len(buffer)):
        raise OSError
    return Path(buffer.value) / "explorer.exe"


def open_directory(path: Path) -> None:
    subprocess.Popen([explorer(), path])


def launch(path: Path, folder: bool) -> None:
    if folder:
        subprocess.Popen([explorer(), "/select,", path])
    else:
        os.startfile(path, "open")


def open_result(result: Result, identity: FileStamp | None, folder: bool) -> bool:
    if identity is None or stamp(result) != identity:
        return False
    launch(result.path, folder)
    return True


def clipboard(text: str | None = None) -> str:
    """Read or publish CF_UNICODETEXT using a temporary message-only window."""
    user = ctypes.WinDLL("user32")
    kernel = ctypes.WinDLL("kernel32")
    ptr = ctypes.c_void_p
    for func in (
        user.CreateWindowExW,
        user.GetClipboardData,
        user.SetClipboardData,
        kernel.GlobalAlloc,
        kernel.GlobalLock,
    ):
        func.restype = ptr
    window = user.CreateWindowExW(0, "STATIC", "", 0, 0, 0, 0, 0, ptr(-3), None, None, None)
    if not window:
        raise OSError
    try:
        if not user.OpenClipboard(ptr(window)):
            raise OSError
        try:
            if text is None:
                handle = ptr(user.GetClipboardData(13))
                address = kernel.GlobalLock(handle)
                if not address:
                    raise OSError
                try:
                    kernel.GlobalSize.restype = ctypes.c_size_t
                    size = kernel.GlobalSize(handle)
                    if not size or size > 4 * 1024 * 1024:
                        raise ValueError
                    return (
                        ctypes.string_at(address, size)
                        .decode("utf-16-le", errors="replace")
                        .partition("\0")[0]
                    )
                finally:
                    kernel.GlobalUnlock(handle)
            data = ctypes.create_unicode_buffer(text)
            handle = ptr(kernel.GlobalAlloc(2, ctypes.sizeof(data)))
            address = kernel.GlobalLock(handle)
            if not address:
                kernel.GlobalFree(handle)
                raise OSError
            ctypes.memmove(address, data, ctypes.sizeof(data))
            kernel.GlobalUnlock(handle)
            if not user.EmptyClipboard() or not user.SetClipboardData(13, handle):
                kernel.GlobalFree(handle)
                raise OSError
            return text
        finally:
            user.CloseClipboard()
    finally:
        user.DestroyWindow(ptr(window))

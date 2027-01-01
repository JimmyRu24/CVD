"""Filesystem probes and the optional native Windows folder chooser."""

import signal
import tempfile
from pathlib import Path
from threading import Event

from platformdirs import user_downloads_path

from cvd.media.checkpoint import FolderLink, check_folder
from cvd.media.models import DownloadError
from cvd.media.process import Port, worker
from cvd.settings import parse_directory


def default_directory() -> Path:
    return parse_directory(str(user_downloads_path())) / "CVD Downloaded files"


class LinkedDirectory(OSError):
    """The selected path contains a link or Windows reparse point."""


def check_directory(path: Path, *, create: bool = False) -> None:
    parse_directory(str(path))
    try:
        if create:
            for part in (*reversed(path.parents), path):
                try:
                    part.lstat()
                except FileNotFoundError:
                    part.mkdir(exist_ok=True)
                if not part.is_dir() and not part.is_symlink():
                    raise NotADirectoryError
                check_folder(part)
        if not path.is_dir() and not path.is_symlink():
            raise NotADirectoryError
        check_folder(path)
    except FolderLink as exc:
        raise LinkedDirectory from exc
    except DownloadError as exc:
        raise OSError from exc
    with tempfile.NamedTemporaryFile(prefix=".cvd-", dir=path) as probe:
        probe.write(b"CVD")
        probe.flush()


def choose_directory(title: str, initial: Path | None) -> Path | None:
    """Cancellation returns None. A missing or unusable Tk triggers manual entry."""
    try:
        import tkinter as tk
        from tkinter.filedialog import askdirectory
    except ImportError as error:
        raise OSError from error
    try:
        root = tk.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            result = askdirectory(
                parent=root,
                title=title,
                mustexist=True,
                initialdir=str(initial) if initial else "",
            )
            return parse_directory(result) if result else None
        finally:
            root.destroy()
    except (tk.TclError, RuntimeError) as error:
        raise OSError from error


def file_picker(port: Port) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    title = port.recv()
    try:
        import tkinter as tk
        from tkinter.filedialog import askopenfilename

        root = tk.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            result = askopenfilename(parent=root, title=str(title))
        finally:
            root.destroy()
        port.send(str(result) if result else None)
    except Exception:
        port.send(False)


def choose_file(title: str, stop: Event) -> str | None:
    """A native window in its own kill-on-close process, including during Ctrl+C."""
    with worker(file_picker) as port:
        port.send(title)
        while not stop.is_set():
            if port.poll(0.08):
                path = port.recv()
                if path is None or isinstance(path, str):
                    return path
                raise OSError
    return None

"""Resolve per-user locations independently of the executable and working directory."""

import os
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from platformdirs import user_data_path

from cvd.errors import StorageError


@dataclass(frozen=True, slots=True)
class AppPaths:
    root: Path

    def __post_init__(self) -> None:
        if not self.root.is_absolute():
            raise StorageError

    @classmethod
    def discover(cls) -> Self:
        local = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
        if local:
            return cls(Path(local) / "CVD")
        try:
            return cls(user_data_path("CVD", appauthor=False, roaming=False))
        except OSError as error:
            raise StorageError from error

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def cache(self) -> Path:
        return self.root / "cache"

    @property
    def settings(self) -> Path:
        return self.root / "settings.json"

    @property
    def queue(self) -> Path:
        return self.root / "queue.db"

    @property
    def history(self) -> Path:
        return self.root / "history.db"

    def ensure_directories(self) -> None:
        try:
            self.cache.mkdir(parents=True, exist_ok=True)
            with suppress(OSError):
                self.logs.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise StorageError from error

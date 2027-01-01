"""Versioned preferences and replace-on-success storage, independent of the UI."""

import json
import os
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from cvd.network import DIRECT, DNS, Network, Proxy
from cvd.storage import regular_file

SCHEMA: Final = 5


class Encoder(StrEnum):
    AUTO = "auto"
    CPU = "cpu"
    NVENC = "nvenc"
    AMF = "amf"
    QSV = "qsv"


class Language(StrEnum):
    RU = "ru"
    EN = "en"


class Theme(StrEnum):
    SYSTEM = "system"
    BLACK = "black"


class Motion(StrEnum):
    FULL = "full"
    REDUCED = "reduced"
    OFF = "off"


class Problem(StrEnum):
    INVALID = "invalid"
    NEWER = "newer"
    UNREADABLE = "unreadable"


class SaveError(Exception):
    """The candidate was not committed."""


class NewerSchema(ValueError):
    """A later version must not be silently downgraded."""


def parse_directory(value: str) -> Path:
    if not value or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
        raise ValueError("Invalid directory")
    value.encode("utf-8")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("Expected an absolute path")
    if os.name == "nt":
        if path.drive.startswith(("\\\\.\\", "\\\\?\\")):
            raise ValueError("Expected a filesystem path")
        for part in path.parts[1:]:
            if part.endswith((" ", ".")) or any(c in '<>:"|?*' for c in part):
                raise ValueError("Invalid Windows name")
    return path


def checked_limit(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 10:
        raise ValueError("Invalid download limit")
    return value


@dataclass(frozen=True, slots=True)
class Settings:
    language: Language = Language.RU
    theme: Theme = Theme.SYSTEM
    download_directory: Path | None = None
    concurrent_downloads: int = 3
    network: Network = DIRECT
    motion: Motion = Motion.FULL
    record_history: bool = True
    encoder: Encoder = Encoder.AUTO

    @property
    def setup_complete(self) -> bool:
        return self.download_directory is not None

    def encode(self) -> bytes:
        if not isinstance(self.language, Language) or not isinstance(self.theme, Theme):
            raise ValueError("Invalid preferences")
        if not isinstance(self.motion, Motion) or type(self.record_history) is not bool:
            raise ValueError("Invalid preferences")
        if not isinstance(self.encoder, Encoder):
            raise ValueError("Invalid encoder")
        path = self.download_directory
        if path is not None:
            if not isinstance(path, Path):
                raise ValueError("Invalid path type")
            parse_directory(str(path))
        data = {
            "schema_version": SCHEMA,
            "encoder": self.encoder.value,
            "network": {
                "mode": self.network.mode.value,
                "address": self.network.address,
                "rate": self.network.rate,
                "dns": self.network.dns.value,
            },
            "concurrent_downloads": checked_limit(self.concurrent_downloads),
            "setup_complete": self.setup_complete,
            "language": self.language.value,
            "theme": self.theme.value,
            "motion": self.motion.value,
            "record_history": self.record_history,
            "download_directory": str(path) if path is not None else None,
        }
        return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate field")
    return result


def decode(raw: bytes) -> Settings:
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int:
        raise ValueError("Invalid schema")
    version = data["schema_version"]
    if version > SCHEMA:
        raise NewerSchema
    limit = checked_limit(data.pop("concurrent_downloads", 3))
    fields = {"schema_version", "setup_complete", "language", "theme", "download_directory"}
    network = Network()
    motion = Motion.FULL
    record_history = True
    encoder = Encoder(data.pop("encoder", None)) if version == SCHEMA else Encoder.AUTO
    if version in (2, 3, 4, SCHEMA):
        if version in (4, SCHEMA):
            motion = Motion(data.pop("motion", None))
            record_history = data.pop("record_history", None)
            if type(record_history) is not bool:
                raise ValueError("record_history")
        elif version == 3:
            options = data.pop("eye", None)
            if not isinstance(options, dict) or options.keys() != {"motion", "tracking", "glitch"}:
                raise ValueError("eye")
            if type(options["tracking"]) is not bool or type(options["glitch"]) is not bool:
                raise ValueError("legacy animation")
            motion = Motion(options["motion"])
        net = data.pop("network", None)
        if (
            not isinstance(net, dict)
            or net.keys() not in ({"mode", "address", "rate"}, {"mode", "address", "rate", "dns"})
            or not isinstance(net["mode"], str)
        ):
            raise ValueError("network")
        network = Network(
            Proxy(net["mode"]), net["address"], net["rate"], DNS(net.get("dns", "system"))
        )
    if version not in (1, 2, 3, 4, SCHEMA) or data.keys() != fields:
        raise ValueError("Unsupported settings")
    complete, directory = data["setup_complete"], data["download_directory"]
    if type(complete) is not bool or not all(
        isinstance(data[k], str) for k in ("language", "theme")
    ):
        raise ValueError("Invalid field type")
    if complete and isinstance(directory, str):
        path = parse_directory(directory)
    elif not complete and directory is None:
        path = None
    else:
        raise ValueError("Inconsistent setup")
    return Settings(
        Language(data["language"]),
        Theme(data["theme"]),
        path,
        limit,
        network,
        motion,
        record_history,
        encoder,
    )


def _write(path: Path, payload: bytes, suffix: str) -> Path:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix="settings-", suffix=suffix, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        return temporary
    except OSError:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise


class SettingsStore:
    """Hold the exact loaded bytes so external changes cannot be ignored on save."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.problem: Problem | None = None
        self._original: bytes | None = None
        self._loaded = False

    def _read(self) -> bytes | None:
        try:
            return self.path.read_bytes() if regular_file(self.path) else None
        except FileNotFoundError:
            return None

    def load(self) -> Settings:
        self.problem = None
        self._loaded = True
        try:
            self._original = self._read()
            if self._original is not None:
                return decode(self._original)
        except OSError:
            self.problem = Problem.UNREADABLE
        except NewerSchema:
            self.problem = Problem.NEWER
        except (ValueError, RecursionError):
            self.problem = Problem.INVALID
        return Settings()

    def save(self, settings: Settings, *, recover: bool = False) -> None:
        if not self._loaded or self.problem is Problem.UNREADABLE or (self.problem and not recover):
            raise SaveError
        try:
            data = settings.encode()
            if self._read() != self._original:
                raise SaveError
            if (
                self._original is not None
                and not self.problem
                and decode(self._original) == settings
            ):
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            pending = _write(self.path, data, ".tmp")
            try:
                if self._original is not None and (
                    self.problem or json.loads(self._original)["schema_version"] < SCHEMA
                ):
                    backup = _write(self.path, self._original, ".bak")
                    if not regular_file(backup) or backup.read_bytes() != self._original:
                        raise SaveError
                if self._read() != self._original:
                    raise SaveError
                pending.replace(self.path)
            except (OSError, SaveError):
                pending.unlink(missing_ok=True)
                raise
        except (OSError, ValueError) as error:
            raise SaveError from error
        self.problem = None
        self._original = data

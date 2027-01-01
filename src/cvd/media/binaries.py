"""Pinned media toolchain. Normal application startup never installs software."""

import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Archive:
    version: str
    url: str
    digest: str
    files: tuple[tuple[str, str], ...]


FFMPEG = Archive(
    "9.1",
    "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip",
    "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd",
    (
        ("ffmpeg.exe", "ed8f66cb877087a96f5bbb40a2944f0e764f2ad8870d5cb647360d912e62bc07"),
        ("ffprobe.exe", "df0199f606faa88e9ad192732a7c3987acfb647663534c297772e17730611a08"),
    ),
)
DENO = Archive(
    "2.9.9",
    "https://github.com/denoland/deno/releases/download/v2.9.9/deno-x86_64-pc-windows-msvc.zip",
    "efdeb5d780faba02b4af2dddaaae6b360c188f97f0e43774df56e0240b7aeade",
    (("deno.exe", "0c4af03c7512cd49fb3133539a75d4df13359ea4dc60fbf0029c8303ec061b88"),),
)


def minimal() -> bool:
    root = getattr(sys, "_MEIPASS", None)
    return bool(root and (Path(root) / "CVD-MINIMAL").is_file())


def base_directory() -> Path:
    from cvd.paths import AppPaths

    return AppPaths.discover().root / "tools" / f"ffmpeg-{FFMPEG.version}_deno-{DENO.version}"


def directory() -> Path:
    if minimal():
        from cvd.storage import regular_file

        base = base_directory()
        marker = base.with_suffix(base.suffix + ".active")
        try:
            if regular_file(marker) and marker.stat().st_size == 32:
                token = marker.read_bytes()
                if re.fullmatch(rb"[0-9a-f]{32}", token):
                    return base.with_name(base.name + "-" + token.decode("ascii"))
        except FileNotFoundError:
            pass
        return base
    return Path(getattr(sys, "_MEIPASS", sys.prefix)) / "cvd-media"


def matches(path: Path, digest: str) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest() == digest
    except OSError:
        return False


def issue(folder: Path, packages: tuple[Archive, ...]) -> str | None:
    """Only vetted filenames enter diagnostics, never names supplied by a directory."""
    from cvd.media.checkpoint import check_folder, identity
    from cvd.media.models import DownloadError

    try:
        if minimal():
            check_folder(folder)
            expected = {name for group in (FFMPEG, DENO) for name, _ in group.files}
            actual = {item.name for item in folder.iterdir()}
            if expected - actual:
                return "Нет файла / Missing file  " + ", ".join(sorted(expected - actual))
            if actual - expected:
                return "Посторонние файлы / Unexpected files"
            for name in expected:
                identity(folder / name)
        for package in packages:
            for name, digest in package.files:
                if not matches(folder / name, digest):
                    return "Ошибка SHA-256 / SHA-256 mismatch  " + name
    except (OSError, DownloadError):
        return "Путь недоступен или небезопасен / Folder inaccessible or unsafe"
    return None


def installed(package: Archive) -> bool:
    return issue(directory(), (package,)) is None

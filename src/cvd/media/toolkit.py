"""Verify and install pinned media archives for the minimal package."""

import hashlib
import os
import subprocess
import tempfile
import zipfile
from pathlib import Path
from threading import Event
from uuid import uuid4

from cvd.media.binaries import (
    DENO,
    FFMPEG,
    Archive,
    base_directory,
    directory,
    installed,
    issue,
    matches,
    minimal,
)
from cvd.media.checkpoint import check_folder, identity
from cvd.media.models import DownloadError, Reason
from cvd.media.tool_download import Report, Status, obtain
from cvd.network import Network
from cvd.storage import regular_file


def check_version(path: Path, version: str) -> str:
    deno = path.name == "deno.exe"
    flag = "--version" if deno else "-version"
    result = subprocess.run(
        [path, flag],
        cwd=path.parent,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env={**os.environ, "DENO_NO_UPDATE_CHECK": "1"},
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        timeout=15,
        check=True,
    )
    first = result.stdout.decode("utf8", errors="replace").partition("\n")[0].strip()
    if not first.startswith(f"deno {version} " if deno else f"{path.stem} version {version}-"):
        raise ValueError("tool version")
    return first


def unpack(package: Archive, folder: Path, staging: Path, report: Report) -> None:
    path = folder / package.url.rsplit("/", 1)[1]
    identity(path)
    report(Status("verify", path.name))
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != package.digest:
            raise ValueError("archive SHA-256")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            for name, expected in package.files:
                (member,) = [p for p in archive.infolist() if p.filename.rsplit("/", 1)[-1] == name]
                if member.file_size > 256 * 1024 * 1024:
                    raise ValueError("member size")
                target = staging / name
                with archive.open(member) as source, target.open("xb") as dest:
                    while block := source.read(1024 * 1024):
                        dest.write(block)
                        report(Status("unpack", name, dest.tell(), member.file_size))
                    dest.flush()
                    os.fsync(dest.fileno())
                if not matches(target, expected):
                    raise ValueError("binary SHA-256")


def ready() -> bool:
    return all(installed(package) for package in (FFMPEG, DENO))


def publish(staging: Path, target: Path) -> None:
    """A first install publishes via rename. A repair switches a single pointer."""
    if directory() != target:
        raise FileExistsError
    if not target.exists() and not target.is_symlink():
        staging.rename(target)
        return
    if ready():
        return
    base = base_directory()
    active = base.with_name(base.name + ".active")
    if regular_file(active):
        raw = active.read_bytes()
        if len(raw) != 32 or target == base:
            raise FileExistsError
    token = uuid4().hex
    new = base.with_name(base.name + "-" + token)
    marker = staging.parent / "switch"
    with marker.open("xb") as f:
        f.write(token.encode("ascii"))
        f.flush()
        os.fsync(f.fileno())
    staging.rename(new)
    try:
        if directory() != target or ready():
            raise FileExistsError
        marker.replace(active)
    except BaseException:
        new.rename(staging)
        raise


def install(
    folder: Path | None, network: Network, stop: Event, notify: Report, *, repair: bool = True
) -> None:
    def report(event: Status) -> None:
        if stop.is_set():
            raise DownloadError(Reason.CANCELLED)
        notify(event)

    if not minimal():
        raise ValueError("Minimal only")
    if folder is not None:
        if not folder.is_absolute() or folder.drive.startswith("\\\\"):
            raise ValueError("local folder required")
        check_folder(folder)
    target = directory()
    if target.drive.startswith("\\\\"):
        raise ValueError("local profile required")
    for parent in reversed(target.parents):
        if not parent.exists():
            parent.mkdir(exist_ok=True)
        identity(parent, directory=True)
    owner = check_folder(target.parent)
    if target.exists() or target.is_symlink():
        if ready():
            return
        if not repair:
            raise FileExistsError
    report(Status("prepare"))
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".install-") as temp:
        staging = Path(temp) / "verified"
        staging.mkdir()
        if folder is None:
            folder = Path(temp)
            obtain(folder, network, stop, report)
        for package in (FFMPEG, DENO):
            unpack(package, folder, staging, report)
        for package in (FFMPEG, DENO):
            for name, _ in package.files:
                report(Status("check", name))
                check_version(staging / name, package.version)
        if check_folder(target.parent) != owner or issue(staging, (FFMPEG, DENO)):
            raise ValueError("verification")
        report(Status("commit"))
        if stop.is_set():
            raise DownloadError(Reason.CANCELLED)
        publish(staging, target)


def install_local(folder: Path) -> None:
    install(folder, Network(), Event(), lambda _: None, repair=False)

"""Install the pinned x64 tools in the current CVD environment, never on PATH."""

import argparse
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.request import urlopen

from cvd.media.binaries import DENO, FFMPEG, Archive, directory, matches
from cvd.media.toolkit import check_version


def install(package: Archive, cache: Path, check_only: bool) -> None:
    target = directory()
    missing = []
    for name, digest in package.files:
        dest = target / name
        if matches(dest, digest):
            print(check_version(dest, package.version))
        elif dest.exists() or dest.is_symlink():
            raise ValueError(f"Unrecognized file, left unchanged: {dest}")
        else:
            missing.append((name, digest))
    if not missing:
        return
    if check_only:
        raise ValueError(f"Missing {missing[0][0]}")
    target.mkdir(exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / package.url.rsplit("/", 1)[1]
    if not archive.exists():
        print(f"Downloading {archive.name}", flush=True)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            part = Path(tmp) / "download"
            with urlopen(package.url, timeout=90) as response, part.open("xb") as file:
                if not response.url.startswith("https://"):
                    raise ValueError("Insecure redirect")
                shutil.copyfileobj(response, file, 1024 * 1024)
            if not matches(part, package.digest):
                raise ValueError("Archive SHA-256 mismatch")
            part.rename(archive)
    elif not matches(archive, package.digest):
        raise ValueError(f"Archive SHA-256 mismatch: {archive}")
    with zipfile.ZipFile(archive) as source, tempfile.TemporaryDirectory(dir=target) as tmp:
        for name, digest in missing:
            (member,) = [item for item in source.namelist() if item.rsplit("/", 1)[-1] == name]
            exe = Path(tmp) / name
            with source.open(member) as data, exe.open("xb") as file:
                shutil.copyfileobj(data, file, 1024 * 1024)
            if not matches(exe, digest):
                raise ValueError(f"Invalid digest of {name}")
            print(check_version(exe, package.version))
            exe.rename(target / name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify only, offline")
    args = parser.parse_args()
    if os.name != "nt" or platform.machine().lower() not in ("amd64", "x86_64"):
        parser.error("Requires Windows x64")
    if sys.prefix == sys.base_prefix:
        parser.error("Run with the project's .venv interpreter")
    try:
        for package in (FFMPEG, DENO):
            install(
                package, Path(__file__).resolve().parents[1] / "work" / "media-archives", args.check
            )
    except (OSError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        print(f"Setup failed: {error}", file=sys.stderr)
        return 1
    print(f"Verified {directory()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

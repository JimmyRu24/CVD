"""Bind a clean build to its inputs and inspect the frozen image before publishing."""

import hashlib
import json
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def windows_version(version: str) -> tuple[int, int, int, int]:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)\.(\d+))?", version)
    if not match:
        raise ValueError(f"Unsupported version {version}")
    major, minor, patch = (int(match[i]) for i in range(1, 4))
    if max(major, minor, patch) > 65535:
        raise ValueError("Invalid Windows version")
    revision = 65535
    if match[4]:
        serial = int(match[5])
        if not 1 <= serial <= 19999:
            raise ValueError("Invalid prerelease serial")
        revision = {"alpha": 0, "beta": 20000, "rc": 40000}[match[4]] + serial
    return major, minor, patch, revision


def inputs(root: Path) -> dict[str, str]:
    paths = [root / name for name in ("pyproject.toml", "uv.lock", "LICENSE")]
    for folder in ("src/cvd", "packaging", "tools"):
        paths.extend(
            p
            for p in (root / folder).rglob("*")
            if p.is_file()
            and "__pycache__" not in p.parts
            and p.suffix not in {".pyc", ".png", ".md"}
        )
    return {p.relative_to(root).as_posix(): digest(p.read_bytes()) for p in sorted(paths)}


def project_version(root: Path) -> str:
    project = tomllib.loads((root / "pyproject.toml").read_text("utf8"))["project"]
    if project["license"] != "GPL-3.0-only":
        raise ValueError("Unexpected project license")
    return str(project["version"])


def inspect_image(
    path: Path, version: str, edition: str, notices: bytes, identity: bytes, license_text: bytes
) -> None:
    import pefile
    from PyInstaller.archive.readers import CArchiveReader

    with pefile.PE(str(path), fast_load=True) as image:
        image.parse_data_directories(directories=[2])
        info = image.VS_FIXEDFILEINFO[0]
        strings = image.FileInfo[0][0].StringTable[0].entries
        expected = windows_version(version)
        if image.FILE_HEADER.Machine != 0x8664 or image.OPTIONAL_HEADER.Subsystem != 3:
            raise ValueError("Expected Windows x64 console")
        for key in ("FileVersion", "ProductVersion"):
            high = getattr(info, key + "MS")
            low = getattr(info, key + "LS")
            if (high >> 16, high & 65535, low >> 16, low & 65535) != expected:
                raise ValueError(f"Invalid numeric {key}")
            if strings[key.encode()] != version.encode():
                raise ValueError(f"Invalid string {key}")
        if bool(info.FileFlags & 2) != ("-" in version) or not info.FileFlagsMask & 2:
            raise ValueError("Wrong prerelease flag")
        if strings[b"FileDescription"] != b"Console Video Downloader " + edition.encode():
            raise ValueError("Wrong edition")
    archive = CArchiveReader(path)
    names = set(archive.toc)
    for name, content in (
        ("THIRD-PARTY.txt", notices),
        ("CVD-BUILD.json", identity),
        ("LICENSE", license_text),
    ):
        if name not in names or archive.extract(name) != content:
            raise ValueError(f"Embedded {name} mismatch")
    if not notices.startswith(f"CVD {version} / Windows x64 / {edition} (".encode()):
        raise ValueError("Wrong notices")
    (metadata,) = [n for n in names if n.startswith("cvd-") and n.endswith(".dist-info\\METADATA")]
    raw = archive.extract(metadata).decode().splitlines()
    if "License-Expression: GPL-3.0-only" not in raw or (
        "Version: " + version.replace("-rc.", "rc") not in raw
    ):
        raise ValueError("Wrong wheel metadata")
    minimal = edition == "Minimal"
    if ("CVD-MINIMAL" in names) != minimal:
        raise ValueError("Wrong marker")
    if minimal and archive.extract("CVD-MINIMAL") != version.encode():
        raise ValueError("Stale marker")
    tools = {n.lower() for n in names if n.lower().endswith(".exe")}
    if minimal and (tools or any(n.lower().startswith("cvd-media") for n in names)):
        raise ValueError("External tool in Minimal")
    if not minimal and tools != {f"cvd-media\\{n}.exe" for n in ("ffmpeg", "ffprobe", "deno")}:
        raise ValueError("Incomplete Standalone")
    if any(Path(n).name.lower().startswith(("vcruntime", "msvcp14")) for n in names):
        raise ValueError("Unexpected Microsoft runtime")
    modules = archive.open_embedded_archive("PYZ.pyz").toc
    if not {"cvd.cli", "cvd.logo.gyro", "cvd.media.toolkit", "yt_dlp"} <= modules.keys():
        raise ValueError("Missing core modules")


def verify_minimal(root: Path, data: bytes, notices: bytes = b"") -> None:
    stage = root / "work/production"
    receipt = stage / "verified.json"
    if not receipt.is_file():
        raise ValueError("No completed build")
    result = json.loads(receipt.read_bytes())
    version = project_version(root)
    identity = (stage / "CVD-BUILD.json").read_bytes()
    if (
        digest(identity) != result["identity"]
        or json.loads(identity)["inputs"] != inputs(root)
        or result["version"] != version
        or digest(data) != result["Minimal"]
        or digest(notices) != result["notices"]
    ):
        raise ValueError("Build inputs, binary or notices changed")
    # Inspect the exact bytes that will be written, even if the build path changes.
    with tempfile.TemporaryDirectory(dir=stage) as folder:
        path = Path(folder) / "CVD.exe"
        path.write_bytes(data)
        inspect_image(path, version, "Minimal", notices, identity, (root / "LICENSE").read_bytes())


def finish(root: Path) -> None:
    stage = root / "work/production"
    version = project_version(root)
    identity = (stage / "CVD-BUILD.json").read_bytes()
    if json.loads(identity)["inputs"] != inputs(root):
        raise ValueError("Sources changed during build")
    result = {"identity": digest(identity), "version": version}
    for label, suffix in (("Minimal", "-minimal"), ("Standalone", "")):
        binary = stage / f"dist/CVD{suffix}.exe"
        notices = (stage / f"THIRD-PARTY{suffix}.txt").read_bytes()
        inspect_image(binary, version, label, notices, identity, (root / "LICENSE").read_bytes())
        if label == "Minimal":
            result["notices"] = digest(notices)
        output = subprocess.check_output([binary, "--version"], cwd=stage, timeout=60)
        if output.decode().strip() != "CVD " + version:
            raise ValueError("Wrong command-line version")
        result[label] = digest(binary.read_bytes())
        print(label, version, windows_version(version), result[label])
    subprocess.run([stage / "dist/CVD.exe", "--check-bundle"], check=True, timeout=100)
    with (stage / "verified.json").open("x", encoding="utf8") as file:
        json.dump(result, file, sort_keys=True)


if __name__ == "__main__":
    finish(Path(sys.argv[1]))

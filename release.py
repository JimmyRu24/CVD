"""Assemble the public source tree and both release archives after a clean Windows build."""

import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path
from urllib.request import urlopen


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def distribution_source(path: Path, cache: Path) -> Path:
    """Drop upstream dummy credentials, never the source of a shipped module."""
    if ".tar." not in path.name:
        return path
    pem = re.compile(rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")
    end = re.compile(rb"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")
    omissions = []
    edited = {}
    with tarfile.open(path) as archive:
        for item in archive:
            if not item.isfile():
                continue
            stream = archive.extractfile(item)
            if stream is None:
                raise ValueError(item.name)
            data = stream.read()
            if not item.name.endswith((".key", ".pfx", ".p12")) and not pem.search(data):
                continue
            # A Perl assertion matches a PEM header. There is no key in this file.
            if item.name.endswith("/25-test_req.t") and not end.search(data):
                continue
            if not re.search(
                r"/(tests?|SelfTest|dummyserver|apps|demos|doc|fuzz)/", item.name, re.I
            ):
                raise ValueError(f"Unexpected key location {item.name}")
            if item.name.endswith((".c", ".py", ".t", ".pod", ".rst")):
                while begin := pem.search(data):
                    finish = end.search(data, begin.end())
                    if finish is None:
                        raise ValueError(item.name)
                    data = (
                        data[: begin.start()] + b"[CVD: example key omitted]" + data[finish.end() :]
                    )
                edited[item.name] = data
            else:
                omissions.append(item.name)
    if not omissions and not edited:
        return path
    destination = cache / "filtered" / (path.name.split(".tar.")[0] + ".source.tar.gz")
    destination.parent.mkdir(exist_ok=True, parents=True)
    with (
        tarfile.open(path) as archive,
        tarfile.open(destination, "w:gz", compresslevel=3) as output,
    ):
        for item in archive:
            if item.name in omissions:
                continue
            if item.name in edited:
                # PAX size overrides the legacy header, including during readback.
                item.pax_headers.pop("size", None)
                item.size = len(edited[item.name])
                output.addfile(item, io.BytesIO(edited[item.name]))
            else:
                output.addfile(item, archive.extractfile(item) if item.isfile() else None)
        note = (
            "CVD source packaging, 2026-12-31. Upstream example and test keys removed.\n"
            "Original archive and SHA-256 in packaging/source-lock.json. "
            "Use the upstream archive for upstream tests.\n"
            + "\n".join(f"Removed {name}" for name in omissions)
            + "\n"
            + "\n".join(f"Redacted sample key in {name}" for name in edited)
        ).encode()
        info = tarfile.TarInfo("CVD-SOURCE-CHANGES.txt")
        info.size = len(note)
        output.addfile(info, io.BytesIO(note))
        expected = set(archive.getnames()) - set(omissions)
    with tarfile.open(destination) as check:
        if set(check.getnames()) != expected | {info.name}:
            raise ValueError(f"Incomplete source archive {path.name}")
        for name, value in edited.items():
            entry = check.extractfile(name)
            if entry is None or entry.read() != value:
                raise ValueError(f"Incorrect source entry {name}")
    return destination


def sources(root: Path, cache: Path) -> dict[str, Path]:
    lock = json.loads((root / "packaging/source-lock.json").read_bytes())
    packages = tomllib.loads((root / "uv.lock").read_text("utf8"))["package"]
    pinned = {p["sdist"]["url"]: p["sdist"]["hash"] for p in packages if "sdist" in p}
    sources_by_name = {}
    for name, info in lock.items():
        path = cache / name
        url = info["url"]
        if not url.startswith("https://") or not path.resolve().is_relative_to(cache.resolve()):
            raise ValueError(name)
        if name.startswith("pypi/") and pinned.get(url) != "sha256:" + info["sha256"]:
            raise ValueError(f"{name} does not match uv.lock")
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with urlopen(url, timeout=90) as response:
                data = response.read()
            if sha(data) != info["sha256"]:
                raise ValueError(f"Incorrect source download for {name}")
            with path.open("xb") as file:
                file.write(data)
        if sha(path.read_bytes()) != info["sha256"]:
            raise ValueError(f"Incorrect cached source for {name}")
        dist = distribution_source(path, cache)
        sources_by_name["third-party-sources/" + dist.relative_to(cache).as_posix()] = dist
    return sources_by_name


def repository(root: Path) -> dict[str, Path]:
    names = (
        "LICENSE",
        ".gitignore",
        ".gitattributes",
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "README-RU.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "release.py",
        "docs/ARCHITECTURE.md",
        "docs/BUILD.md",
        "docs/assets/logo.png",
        "docs/assets/README.md",
    )
    files = {name: root / name for name in names}
    for key in ("src/cvd", "tools", "packaging", "tests"):
        for path in (root / key).rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix not in {
                ".py",
                ".tcss",
                ".toml",
                ".txt",
                ".json",
                ".ico",
                ".spec",
                ".md",
                ".cmd",
                ".png",
            }:
                raise ValueError(f"Unexpected source file {path.name}")
            files[path.relative_to(root).as_posix()] = path
    files["THIRD-PARTY-NOTICES.txt"] = root / "work/production/THIRD-PARTY-minimal.txt"
    for name, file in files.items():
        if not file.is_file() or file.resolve() != file or "CVD-MIT-DRAFT" in name:
            raise ValueError(name)
    return files


def assemble(root: Path, cache: Path, out: Path) -> None:
    version = tomllib.loads((root / "pyproject.toml").read_text("utf8"))["project"]["version"]
    if out.exists():
        raise FileExistsError("Choose a new output directory")
    repo = repository(root)
    dependencies = sources(root, cache)
    (cert,) = (
        p for n, p in dependencies.items() if n.startswith("third-party-sources/pypi/certifi-")
    )
    public = out / "Public"
    command = [sys.executable, root / "packaging/minimal.py", cert, public]
    subprocess.run(command, cwd=root, check=True)
    for name, path in repo.items():
        destination = out / "GitHub" / name
        destination.parent.mkdir(exist_ok=True, parents=True)
        with destination.open("xb") as output:
            output.write(path.read_bytes())
    prefix = f"CVD-{version}/"
    source = public / f"CVD-{version}-Source.zip"
    members = repo | dependencies
    with zipfile.ZipFile(source, "x", zipfile.ZIP_DEFLATED) as archive:
        for name, path in sorted(members.items()):
            method = zipfile.ZIP_STORED if name in dependencies else zipfile.ZIP_DEFLATED
            archive.writestr(prefix + name, path.read_bytes(), compress_type=method)
    with zipfile.ZipFile(source) as archive:
        if archive.testzip() or len(archive.namelist()) != len(members):
            raise ValueError("Invalid source archive")
        for name, path in members.items():
            raw = archive.read(prefix + name)
            if raw != path.read_bytes() or (
                name in repo and raw != (out / "GitHub" / name).read_bytes()
            ):
                raise ValueError(f"Source mismatch for {name}")
    with (public / "SHA256SUMS.txt").open("a", encoding="ascii", newline="\n") as sums:
        sums.write(f"{sha(source.read_bytes())}  {source.name}\n")
    print(f"{len(repo)} repository files and {len(dependencies)} source inputs verified.")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("release.py <upstream cache> <new output folder>")
    assemble(
        Path(__file__).resolve().parent, Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    )

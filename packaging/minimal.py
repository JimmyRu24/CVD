"""Assemble the primary Windows ZIP from an already built Minimal binary and locked sources."""

import sys
import tomllib
import zipfile
from pathlib import Path

from release_checks import digest, project_version, verify_minimal

from cvd import __version__


def check_documents(docs: dict[str, bytes], version: str) -> None:
    for key in ("Minimal-RU.md", "Minimal-EN.md", "RELEASE-NOTES.md", "notices"):
        lines = docs[key].decode("utf8").splitlines()
        if key == "notices":
            valid = lines[:1] == [
                f"CVD {version} / Windows x64 / Minimal (external tools not bundled)"
            ]
        elif key == "RELEASE-NOTES.md":
            valid = lines[:1] == [f"# CVD {version} · Windows x64"]
        else:
            valid = len(lines) > 2 and lines[2].split(" · ")[1:3] == [
                f"**Minimal {version}**",
                "Windows x64",
            ]
        if not valid:
            raise ValueError(f"Stale version in {key}")


def assemble(certifi: Path, output: Path) -> None:
    base = Path(__file__).resolve().parent
    root = base.parent
    stage = root / "work/production"
    if project_version(root) != __version__:
        raise ValueError("Wrong build environment")
    lock = tomllib.loads((root / "uv.lock").read_text("utf8"))
    source = next(p["sdist"] for p in lock["package"] if p["name"] == "certifi")
    cert = certifi.read_bytes()
    if "sha256:" + digest(cert) != source["hash"]:
        raise ValueError("certifi source does not match uv.lock")
    files = {
        "LICENSE": (root / "LICENSE").read_bytes(),
        "SOURCE.md": (base / "SOURCE.md").read_bytes(),
        "CVD.exe": (stage / "dist/CVD-minimal.exe").read_bytes(),
        "Start-CVD.cmd": (base / "Start-CVD.cmd")
        .read_text("ascii")
        .replace("\n", "\r\n")
        .encode("ascii"),
        "RELEASE-NOTES.md": (base / "RELEASE-NOTES.md").read_bytes(),
        "README-RU.md": (base / "Minimal-RU.md").read_bytes(),
        "README-EN.md": (base / "Minimal-EN.md").read_bytes(),
        "THIRD-PARTY-NOTICES.txt": (stage / "THIRD-PARTY-minimal.txt").read_bytes(),
        "tlds.txt": (root / "src/cvd/media/tlds.txt").read_bytes(),
        source["url"].rsplit("/", 1)[1]: cert,
    }
    for image in ("home-ru.png", "home-en.png", "converter-ru.png", "converter-en.png"):
        files["screens/" + image] = (base / "screens" / image).read_bytes()
    check_documents(
        {
            "Minimal-RU.md": files["README-RU.md"],
            "Minimal-EN.md": files["README-EN.md"],
            "RELEASE-NOTES.md": files["RELEASE-NOTES.md"],
            "notices": files["THIRD-PARTY-NOTICES.txt"],
        },
        __version__,
    )
    if f"CVD-{__version__}-Source.zip" not in files["SOURCE.md"].decode():
        raise ValueError("Wrong source reference")
    verify_minimal(root, files["CVD.exe"], files["THIRD-PARTY-NOTICES.txt"])
    files["SHA256SUMS.txt"] = "".join(f"{digest(files[k])}  {k}\n" for k in sorted(files)).encode()
    output.mkdir(parents=True, exist_ok=True)
    package = output / f"CVD-{__version__}-Windows-x64.zip"
    with zipfile.ZipFile(package, "x", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in sorted(files.items()):
            z.writestr(name, data)
    with zipfile.ZipFile(package) as z:
        if set(z.namelist()) != set(files) or any(z.read(k) != v for k, v in files.items()):
            raise ValueError("Minimal archive verification failed")
    public = ("LICENSE", "THIRD-PARTY-NOTICES.txt", "RELEASE-NOTES.md")
    for name, data in files.items():
        if name in public:
            path = output / name
            path.parent.mkdir(exist_ok=True, parents=True)
            with path.open("xb") as target:
                target.write(data)
    checksums = [f"{digest(package.read_bytes())}  {package.name}"]
    for name in sorted(files):
        if name in public:
            checksums.append(f"{digest(files[name])}  {name}")
    with (output / "SHA256SUMS.txt").open("x", encoding="ascii", newline="\n") as manifest:
        manifest.write("\n".join(checksums) + "\n")
    print(package, digest(package.read_bytes()))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("minimal.py <certifi sdist> <output folder>")
    assemble(Path(sys.argv[1]), Path(sys.argv[2]))

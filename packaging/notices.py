"""Assemble notices from the exact wheels, checked archives and review texts."""

import sys
import tomllib
import zipfile
from importlib.metadata import distribution
from importlib.resources import files
from pathlib import Path

from cvd import __version__
from cvd.media.binaries import DENO, FFMPEG, matches

base = Path(__file__).resolve().parent
workspace = base.parent / "work"
stage = workspace / "production"
python = Path(sys.base_prefix)
lines = [
    "THIRD-PARTY NOTICES / Сторонние компоненты",
    "These notices cover third-party materials only. See README-RU.md / README-EN.md.",
    "Both editions use the Microsoft Visual C++ x64 runtime installed separately.",
    "https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist",
    "Includes runtime and build-tool notices. This inventory is not a source offer.",
    "SQLite (public domain) https://www.sqlite.org/copyright.html",
    "Public Suffix List / tlds.txt (modified, MPL 2.0) https://publicsuffix.org/list/",
    "Python " + sys.version.split()[0] + " https://www.python.org/downloads/source/",
    "Tk/Tcl 8.6.14 https://www.tcl.tk/software/tcltk/download.html",
    "Sources of Python runtime dependencies: "
    "https://github.com/astral-sh/python-build-standalone/tree/20260414",
    "OpenSSL 3.5.6 https://github.com/openssl/openssl/tree/openssl-3.5.6",
    "Expat https://github.com/python/cpython/tree/v3.14.4/Modules/expat",
    "libffi https://github.com/python/cpython-source-deps/tree/"
    "16fad4855b3d8c03b5910e405ff3a04395b39a98",
    "zlib-ng https://github.com/python/cpython-source-deps/tree/zlib-ng-2.2.4",
]
locked = tomllib.loads((base.parent / "uv.lock").read_text(encoding="utf-8"))
texts = [
    "BEGIN tlds.txt (MPL 2.0 source)",
    files("cvd.media").joinpath("tlds.txt").read_text(encoding="ascii"),
    "END tlds.txt",
]
for name, path in [
    ("Python", python / "LICENSE.txt"),
    ("Tcl", base / "tcl-LICENSE.txt"),
    ("Tk", python / "tcl/tk8.6/license.terms"),
    ("OpenSSL", base / "openssl-LICENSE.txt"),
    ("Expat", base / "expat-LICENSE.txt"),
    ("libffi", base / "libffi-cpython-LICENSE.txt"),
    ("zlib-ng", base / "zlib-ng-LICENSE.txt"),
    (
        "Unicode data / IDNA and width tables / https://www.unicode.org/license.txt",
        base / "unicode-license.txt",
    ),
    ("wcwidth tables in Rich / https://github.com/jquast/wcwidth", base / "wcwidth-LICENSE.txt"),
    ("Additional CPython components", base / "python-components.txt"),
    ("Additional notices and MPL 2.0", base / "runtime-notices.txt"),
]:
    texts.extend([name, path.read_text(encoding="utf-8")])
spinners = files("rich").joinpath("_spinners.py").read_text(encoding="utf-8")
credits = spinners.split('"""', 2)[1]
if "cli-spinners" not in credits or "Sindre Sorhus" not in credits:
    raise ValueError("Check upstream Rich notice")
texts.extend(["Rich / cli-spinners", credits.strip()])
ejs = files("yt_dlp_ejs.yt.solver").joinpath("lib.min.js").read_text(encoding="utf-8")
header, separator, _ = ejs.partition("*/")
if not separator or "astring" not in header or "meriyah" not in header:
    raise ValueError("Check upstream notices in EJS")
texts.extend(["EJS bundled dependencies / lib.min.js", header + separator])
lines.append("yt-dlp-ejs / lib.min.js / astring (MIT), meriyah (ISC)")
for name in [
    "brotli",
    "certifi",
    "charset-normalizer",
    "colorama",
    "dnspython",
    "idna",
    "linkify-it-py",
    "markdown-it-py",
    "mdit-py-plugins",
    "mdurl",
    "packaging",
    "platformdirs",
    "pycryptodomex",
    "pygments",
    "requests",
    "rich",
    "textual",
    "typing-extensions",
    "urllib3",
    "websockets",
    "yt-dlp",
    "yt-dlp-ejs",
    "pyinstaller",
    "pyinstaller-hooks-contrib",
]:
    dist = distribution(name)
    title = f"{name} {dist.version}"
    if name in {"colorama", "mdit-py-plugins", "packaging", "pyinstaller-hooks-contrib"}:
        title += " (environment notice, no Python module in PYZ)"
    elif name == "pyinstaller":
        title += " (build tools and embedded bootloader)"
    label = dist.metadata.get("License-Expression") or dist.metadata.get("License") or "see text"
    lines.append(
        f"{title} / {label.splitlines()[0]} / https://pypi.org/project/{name}/{dist.version}/"
    )
    if name == "certifi":
        package = next(p for p in locked["package"] if p["name"] == name)
        if package["version"] != dist.version:
            raise ValueError(name)
        lines.append("Unmodified MPL source: " + package["sdist"]["url"])
        lines.append(package["sdist"]["hash"])
    notices = [
        p for p in (dist.files or []) if p.name.lower().startswith(("license", "copying", "notice"))
    ]
    if not notices:
        raise ValueError(name)
    for p in notices:
        texts.extend([f"{title} / {p}", Path(dist.locate_file(p)).read_text(encoding="utf-8")])


def save(label: str, filename: str) -> None:
    header = (
        f"CVD {__version__} / Windows x64 / {label}\n"
        "CVD original code: SPDX-License-Identifier: GPL-3.0-only. No warranty. See LICENSE.\n"
        "See the matching Source ZIP beside the Windows download for buildable sources.\n"
    )
    (stage / filename).write_text(
        header + "\n".join(lines) + "\n\n" + "\n\n".join(texts), encoding="utf-8"
    )


save("Minimal (external tools not bundled)", "THIRD-PARTY-minimal.txt")
(stage / "CVD-MINIMAL").write_text(__version__, encoding="utf-8")
lines.extend(
    [
        "Deno MIT https://github.com/denoland/deno/tree/v" + DENO.version,
        "FFmpeg/FFprobe GPL v3 or later https://github.com/GyanD/codexffmpeg/releases/tag/"
        + FFMPEG.version,
        "FFmpeg upstream https://github.com/FFmpeg/FFmpeg/tree/74e4393595cf2b5857f0da925c4e0dd74ea306e5",
        "https://ffmpeg.org/download.html",
    ]
)
for package in (DENO, FFMPEG):
    lines += [package.url, package.digest]
    lines += [f"{name} SHA256 {digest}" for name, digest in package.files]
archive = workspace / "media-archives" / FFMPEG.url.rsplit("/", 1)[1]
if not matches(archive, FFMPEG.digest):
    raise ValueError("Missing or incorrect FFmpeg archive")
with zipfile.ZipFile(archive) as source:
    (license_name,) = (n for n in source.namelist() if n.endswith("/LICENSE"))
    texts.extend([license_name, source.read(license_name).decode()])
for file in (
    "ffmpeg-license-notes.txt",
    "media-build.txt",
    "deno-LICENSE.txt",
    "deno-components.txt",
    "deno-observed.txt",
):
    texts.extend([file, (base / file).read_text(encoding="utf-8")])
save("Standalone (media tools bundled)", "THIRD-PARTY.txt")

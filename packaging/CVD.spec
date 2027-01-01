# Windows x64, console, one file. Media binaries are verified before Analysis.
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)
from importlib.metadata import version

base = Path(SPECPATH)
import sys
sys.path.insert(0, str(base))
from release_checks import windows_version

work = base.parent / "work" / "production"
tools = work / ".venv" / "cvd-media"
raw = version("cvd")
ver = raw.replace("rc", "-rc.")
parts = windows_version(ver)


def info(label):
    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=parts,
            prodvers=parts,
            mask=63,
            flags=2 if "-" in ver else 0,
            OS=0x40004,
            fileType=1,
            subtype=0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "040904B0",
                        [
                            StringStruct("FileDescription", "Console Video Downloader " + label),
                            StringStruct("FileVersion", ver),
                            StringStruct("ProductVersion", ver),
                            StringStruct("InternalName", "CVD"),
                            StringStruct("OriginalFilename", "CVD.exe"),
                            StringStruct("ProductName", "CVD"),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [1033, 1200])]),
        ],
    )


datas = [(str(tools / name), "cvd-media") for name in ("ffmpeg.exe", "ffprobe.exe", "deno.exe")]
datas += [(str(work / "THIRD-PARTY.txt"), "."), (str(base / "CVD.ico"), ".")]
datas += [(str(base.parent / "LICENSE"), "."), (str(work / "CVD-BUILD.json"), ".")]
for pkg in ("cvd", "textual", "rich", "yt_dlp_ejs", "certifi"):
    datas += collect_data_files(pkg)
for pkg in ("cvd", "yt-dlp", "yt-dlp-ejs", "textual", "rich", "dnspython"):
    datas += copy_metadata(pkg)
hidden = ["tkinter.filedialog", "yt_dlp_ejs.yt.solver", "yt_dlp.networking", "yt_dlp.downloader"]
for pkg in (
    "yt_dlp.extractor",
    "yt_dlp.downloader",
    "yt_dlp.networking",
    "textual.widgets",
    "textual.drivers",
    "dns.rdtypes",
):
    hidden += collect_submodules(pkg)
a = Analysis(
    [str(base / "entry.py")],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    excludes=[
        "mutagen",
        "pytest",
        "_pytest",
        "trustme",
        "mypy",
        "ruff",
        "cryptography",
        "cffi",
        "pycparser",
        "setuptools",
        "IPython",
        "numpy",
        "test",
    ],
    noarchive=False,
)
# Windows 10/11 include the Universal CRT and resolve API sets themselves.
# Resolve the Microsoft VC runtime from Windows, never from a Python/PATH copy.
def external_runtime(item):
    name = Path(item[0]).name.lower()
    return name.endswith(".dll") and name.startswith(
        ("ucrtbase", "api-ms-win-", "vcruntime", "msvcp14", "concrt14", "vcomp14")
    )


a.binaries = [item for item in a.binaries if not external_runtime(item)]
# Windows file dialogs use Tk itself, not the upstream demonstration artwork.
a.datas = [
    item for item in a.datas
    if not external_runtime(item) and Path(item[0]).parts[:2] != ("_tk_data", "images")
]
# An editable installation also has direct_url.json with a local source path.
# Keep the distribution metadata needed for version(), not installer state.
a.datas = [
    item
    for item in a.datas
    if (not item[0].startswith("cvd-" + raw + ".dist-info") or Path(item[0]).name == "METADATA")
    and not (".dist-info" in item[0] and Path(item[0]).name in {
        "INSTALLER", "REQUESTED", "RECORD", "WHEEL", "direct_url.json"
    })
]
# Keep the wheel headers without embedding the development manual.
for i, (name, source, kind) in enumerate(a.datas):
    if name.startswith("cvd-" + raw + ".dist-info") and Path(name).name == "METADATA":
        metadata = work / "METADATA"
        headers = Path(source).read_text(encoding="utf8").partition("\n\n")[0]
        metadata.write_text(headers + "\n\n", encoding="utf8")
        a.datas[i] = (name, str(metadata), kind)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="CVD",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=str(base / "CVD.ico"),
    version=info("Standalone"),
    uac_admin=False,
)


def minimal_entry(item):
    return Path(item[0]).parts[0] not in {"cvd-media", "THIRD-PARTY.txt"}


minimal_data = [item for item in a.datas if minimal_entry(item)]
minimal_data.extend(
    [
        ("THIRD-PARTY.txt", str(work / "THIRD-PARTY-minimal.txt"), "DATA"),
        ("CVD-MINIMAL", str(work / "CVD-MINIMAL"), "DATA"),
    ]
)
minimal_exe = EXE(
    pyz,
    a.scripts,
    [item for item in a.binaries if minimal_entry(item)],
    minimal_data,
    [],
    name="CVD-minimal",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=str(base / "CVD.ico"),
    version=info("Minimal"),
    uac_admin=False,
)

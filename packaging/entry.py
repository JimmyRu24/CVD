"""Windows console entry. Divert frozen children before any application imports."""

import io
import multiprocessing
import os
import sys
from pathlib import Path


def window_icon() -> None:
    """Set both sizes only in our own visible classic console."""
    import ctypes
    from ctypes.wintypes import DWORD, HANDLE, HWND

    kernel, user = ctypes.windll.kernel32, ctypes.windll.user32
    peers = (DWORD * 2)()
    count = kernel.GetConsoleProcessList(peers, len(peers))
    # One-file builds normally attach both the bootloader and the Python child.
    if not 0 < count <= 2 or set(peers[:count]) - {os.getpid(), os.getppid()}:
        return
    kernel.GetConsoleWindow.restype = HWND
    window = HWND(kernel.GetConsoleWindow())
    if not window or not user.IsWindowVisible(window):
        return
    user.LoadImageW.restype = HANDLE
    source = str(Path(__file__).with_name("CVD.ico"))
    for kind, metric in ((0, 49), (1, 11)):
        size = user.GetSystemMetrics(metric)
        icon = HANDLE(user.LoadImageW(None, source, 1, size, size, 0x10))
        if icon:
            user.SendMessageTimeoutW(window, 0x80, kind, icon, 2, 100, None)


def check() -> None:
    import hashlib
    import sqlite3
    import ssl
    import subprocess
    import tkinter
    from importlib.resources import files
    from importlib.util import find_spec
    from tkinter import filedialog

    import certifi
    import dns.message
    from yt_dlp import YoutubeDL, dependencies
    from yt_dlp.extractor import get_info_extractor
    from yt_dlp.extractor.youtube.jsc._builtin.vendor import HASHES, VERSION
    from yt_dlp.postprocessor import EmbedThumbnailPP
    from yt_dlp_ejs.yt.solver import core, lib

    from cvd import __version__
    from cvd.logo.animation import Pose
    from cvd.logo.gyro import Gyroscope, fit
    from cvd.media import doh, source
    from cvd.media.binaries import DENO, FFMPEG, directory, installed, minimal
    from cvd.media.toolkit import check_version
    from cvd.storage import protect

    source.isolate()
    print(
        "CVD",
        __version__,
        "minimal" if minimal() else "standalone",
        "SQLite",
        sqlite3.sqlite_version,
    )
    if find_spec("mutagen") is not None or dependencies.mutagen is not None or not EmbedThumbnailPP:
        raise ValueError("optional dependency")
    print("yt-dlp postprocessors OK, Mutagen absent")
    for group in (FFMPEG, DENO):
        if not installed(group):
            raise ValueError("tool hash")
        for name, digest in group.files:
            exe = directory() / name
            print(check_version(exe, group.version), digest)
    for resource in (
        "locales/en.toml",
        "locales/ru.toml",
        "tui/layout.tcss",
        "tui/titles.toml",
    ):
        if not files("cvd").joinpath(resource).read_bytes():
            raise ValueError("resource")
    if not (
        Gyroscope().render(fit(52, 24), Pose()).text.strip()
        and filedialog.askdirectory
        and filedialog.askopenfilename
        and "com" in doh.TLDS
        and protect(protect(b"CVD"), decrypt=True) == b"CVD"
        and ssl.create_default_context(cafile=certifi.where()).get_ca_certs()
        and dns.message.make_query("localhost", "A").to_wire()
    ):
        raise ValueError("components")
    print(
        "Tcl",
        tkinter.Tcl().eval("info patchlevel"),
        "Tk",
        tkinter.TkVersion,
        "DPAPI DNS TLS resources OK",
    )
    with YoutubeDL(source.options(lambda _: None, True)) as session:
        runtime = session._js_runtimes["deno"].info
        if not (
            runtime
            and runtime.supported
            and runtime.version == DENO.version
            and Path(runtime.path).samefile(directory() / "deno.exe")
        ):
            raise ValueError("runtime not registered")
        print("yt-dlp Deno", runtime.version, "supported")
        adapters = sorted(session._request_director.handlers)
        print("HTTP", *adapters)
        if not {"Requests", "Urllib"} <= set(adapters):
            raise ValueError("adapters")
    if not (get_info_extractor("Youtube")().ie_key() == "Youtube" and core() and lib()):
        raise ValueError("extractor")
    for part, script_body in (("lib", lib()), ("core", core())):
        allowed = {HASHES[f"yt.solver.{part}{suffix}.js"] for suffix in ("", ".min")}
        if hashlib.sha3_512(script_body.encode()).hexdigest() not in allowed:
            raise ValueError("EJS payload")
    print("EJS", VERSION, "verified")
    # Load both local modules through the same dependency boundary as yt-dlp.
    # Exercise the bundled parser only. No provider data or remote code.
    script = (
        lib()
        + "\nfunction require(name) { return (lib.lib ?? lib)[name]; }\n"
        + core()
        + "\nconst ast = require('meriyah').parse('const a = 1;');"
        + "if (typeof jsc.default === 'function' && ast.body.length === 1"
        + " && require('astring').generate(ast).length) console.log('ready');"
    )
    proc = subprocess.run(
        [
            directory() / "deno.exe",
            "run",
            "--ext=js",
            "--no-code-cache",
            "--no-prompt",
            "--no-remote",
            "--no-config",
            "--no-lock",
            "--no-npm",
            "--cached-only",
            "--node-modules-dir=none",
            "-",
        ],
        input=script.encode(),
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=20,
        check=True,
    )
    if proc.stdout.strip() != b"ready":
        raise ValueError("offline JavaScript")
    # A successful run must leave the external installation usable.
    if minimal() and not installed(DENO):
        raise ValueError("tool identity after execution")
    print("YouTube extractor, local EJS, Deno execution OK")


def tools_prompt(args: list[str]) -> int | None:
    """Only Minimal may offer setup. Never start a transfer from the CLI."""
    from cvd.media.binaries import DENO, FFMPEG, directory, issue, minimal

    if not minimal() or args in (["--version"], ["--licenses"]):
        return None
    from threading import Event

    from cvd import __version__
    from cvd.media.models import DownloadError
    from cvd.media.toolkit import install
    from cvd.network import Network

    manual = args[:1] == ["--install-tools"]
    interactive = not args and sys.stdin.isatty() and sys.stdout.isatty()
    usage = 'CVD.exe --install-tools "C:\\Downloads"'
    if args in (["--help"], ["-h"]):
        print("CVD minimal · Установить из локальных ZIP / Install local ZIP files")
        print(usage)
        return None
    try:
        target = directory()
        problem = issue(target, (FFMPEG, DENO))
        if not manual and not problem:
            return None
        if interactive:
            from cvd.tui.installer import Installer

            return None if Installer(target.exists() or target.is_symlink()).run() else 0
        print("CVD", __version__, "minimal")
        if problem and target.exists():
            print(problem)
        print("Нужны два ZIP. Откройте CVD для автоустановки или укажите папку архивов.")
        print("Download these two ZIP files to one local folder or open CVD for automatic setup.")
        for package in (FFMPEG, DENO):
            print(package.url)
            print("SHA-256", package.digest)
        print(r"Папка установки / Install location  %LOCALAPPDATA%\CVD\tools")
        print(usage)
        if manual and len(args) == 2:
            value = args[1].strip()
        else:
            return 2
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        print(
            "Проверка ZIP, программ и версий… / Checking archives, tools and versions…", flush=True
        )
        install(Path(value), Network(), Event(), lambda _: None)
        print("Готово / Tools verified")
        return 0 if manual else None
    except (KeyboardInterrupt, EOFError):
        return 130
    except Exception as exc:
        if isinstance(exc, FileExistsError):
            print("Папка занята. Файлы сохранены. / Destination exists. Files preserved.")
        else:
            if isinstance(exc, DownloadError):
                print("Укажите обычную локальную папку и отдельные копии обоих ZIP без ссылок.")
                print("Use a local folder and independent copies of both ZIP files without links.")
            print("Проверьте папку, версии двух ZIP, SHA-256 и место на диске.")
            print("Check the folder, both ZIP releases, SHA-256 and free space.")
        if interactive:
            try:
                input("Enter — выйти / exit")
            except (KeyboardInterrupt, EOFError):
                return 130
        return 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    # The bilingual tool prompt runs before the normal CLI initializes its streams.
    if isinstance(sys.stdout, io.TextIOWrapper) and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) == 1 and sys.stdout.isatty():
        window_icon()
    status = tools_prompt(sys.argv[1:])
    if status is not None:
        raise SystemExit(status)
    if sys.argv[1:] == ["--check-bundle"]:
        try:
            check()
        except Exception as error:
            print("CVD bundle check failed", type(error).__name__)
            raise SystemExit(1) from None
    elif sys.argv[1:] == ["--licenses"]:
        sys.stdout.reconfigure(encoding="utf-8")
        print(Path(__file__).with_name("THIRD-PARTY.txt").read_text(encoding="utf-8"))
    else:
        from cvd.cli import main

        raise SystemExit(main())

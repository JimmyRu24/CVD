import asyncio
import socket
import sys
from pathlib import Path
from typing import Never

import pytest
from textual.pilot import Pilot

from cvd import __version__, cli, tui
from cvd.app import run
from cvd.errors import InterfaceError, StorageError


def emulate_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


def run_headless(app: tui.CvdApp, *, mouse: bool) -> None:
    assert mouse
    with asyncio.Runner() as runner:
        # Keep the actual Textual event loop and bypass only the Windows console driver.
        super(tui.CvdApp, app).run(headless=True, mouse=mouse, loop=runner.get_loop())


def test_initialization_and_shutdown(data_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def close(pilot: Pilot[object]) -> None:
        assert (data_root / "cache").is_dir()
        assert (data_root / "logs" / "cvd.log").is_file()
        await pilot.press("escape")

    def launch(app: tui.CvdApp, *, mouse: bool) -> None:
        assert mouse
        with asyncio.Runner() as runner:
            super(tui.CvdApp, app).run(
                headless=True, mouse=mouse, auto_pilot=close, loop=runner.get_loop()
            )

    def network_forbidden(*args: object, **kwargs: object) -> Never:
        pytest.fail("Unexpected network access during startup")

    monkeypatch.setattr(socket, "getaddrinfo", network_forbidden)
    monkeypatch.setattr(socket, "create_connection", network_forbidden)
    monkeypatch.setattr(tui.CvdApp, "run", launch)
    assert run() == 0
    assert run() == 0
    log = (data_root / "logs" / "cvd.log").read_text(encoding="utf-8")
    assert log.count(f"CVD {__version__} starting") == 2
    assert log.count("CVD stopped (code 0)") == 2
    assert {path.name for path in data_root.iterdir()} == {"logs", "cache"}


def test_keyboard_interrupt_releases_log(data_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt() -> Never:
        raise KeyboardInterrupt

    monkeypatch.setattr(tui, "run_tui", interrupt)
    assert run() == 130
    log = data_root / "logs" / "cvd.log"
    assert "code 130" in log.read_text(encoding="utf-8")
    log.rename(log.with_name("closed.log"))


def test_startup_error_is_actionable(
    data_root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    emulate_terminal(monkeypatch)
    data_root.parent.mkdir(parents=True)
    data_root.write_bytes(b"preserve")
    assert cli.main([]) == 1
    assert capsys.readouterr().err.strip() == StorageError.public_message
    assert data_root.read_bytes() == b"preserve"


def test_textual_failure_does_not_leak_locals(
    data_root: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_mount(self: tui.CvdApp) -> Never:
        raise RuntimeError("sensitive-example")

    emulate_terminal(monkeypatch)
    monkeypatch.setattr(tui.CvdApp, "run", run_headless)
    monkeypatch.setattr(tui.CvdApp, "on_mount", fail_mount, raising=False)
    assert cli.main([]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.strip() == InterfaceError.public_message + " [UI-EVENT exit=1]"
    log = (data_root / "logs" / "cvd.log").read_text(encoding="utf-8")
    assert "ERROR" in log
    assert "sensitive-example" not in log and "Traceback" not in log


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 input modes")
@pytest.mark.parametrize("fail", [False, True])
def test_console_modes_restored(monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    import ctypes
    import msvcrt
    from types import SimpleNamespace
    from typing import Any

    modes = {1: 0x1F7, 2: 7}

    def read(handle: int, out: Any) -> int:
        out._obj.value = modes[handle]
        return 1

    def write(handle: int, flags: int) -> int:
        modes[handle] = flags
        return 1

    kernel = SimpleNamespace(GetConsoleMode=read, SetConsoleMode=write)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: kernel)
    monkeypatch.setattr(msvcrt, "get_osfhandle", lambda fd: fd)
    monkeypatch.setattr(sys, "__stdin__", SimpleNamespace(isatty=lambda: True, fileno=lambda: 1))
    monkeypatch.setattr(sys, "__stdout__", SimpleNamespace(isatty=lambda: True, fileno=lambda: 2))
    try:
        with tui.terminal_modes():
            assert modes == {1: 0x1B7, 2: 7}
            modes.update({1: 512, 2: 11})
            if fail:
                raise RuntimeError
    except RuntimeError:
        assert fail
    assert modes == {1: 0x1F7, 2: 7}

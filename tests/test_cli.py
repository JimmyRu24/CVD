import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import cvd
from cvd.settings import Language, Settings

PROJECT = Path(__file__).resolve().parents[1]
MODULE = (sys.executable, "-m", "cvd")
COMMAND = (str(Path(sys.executable).with_name("cvd.exe" if sys.platform == "win32" else "cvd")),)


def invoke(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )


def test_package_import_is_quiet_and_does_not_load_ui(data_root: Path) -> None:
    result = invoke(
        sys.executable, "-I", "-c", "import cvd, sys; assert 'textual' not in sys.modules"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == ""
    assert not data_root.exists()


@pytest.mark.parametrize("program", [MODULE, COMMAND], ids=["module", "command"])
def test_help(program: tuple[str, ...], data_root: Path) -> None:
    result = invoke(*program, "--help")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert "Console Video Downloader" in result.stdout
    assert "--help" in result.stdout and "--version" in result.stdout
    assert "Esc или Q" in result.stdout
    assert not data_root.exists()


@pytest.mark.parametrize("program", [MODULE, COMMAND], ids=["module", "command"])
def test_version_matches_project(program: tuple[str, ...], data_root: Path) -> None:
    with (PROJECT / "pyproject.toml").open("rb") as source:
        expected = tomllib.load(source)["project"]["version"]
    assert cvd.__version__ == expected
    result = invoke(*program, "--version")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"CVD {expected}"
    assert result.stderr == ""
    assert not data_root.exists()


@pytest.mark.parametrize("arg", ["--ver", "https://example.invalid/watch?token=private"])
def test_unknown_arguments_are_not_echoed(arg: str, data_root: Path) -> None:
    result = invoke(*COMMAND, arg)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "--help" in result.stderr
    assert arg not in result.stderr
    assert "Traceback" not in result.stderr
    assert not data_root.exists()


def test_no_terminal_fails_promptly(data_root: Path) -> None:
    result = invoke(*MODULE)
    assert result.returncode == 2
    assert "терминал" in result.stderr
    assert "Traceback" not in result.stderr
    assert not data_root.exists()


@pytest.mark.parametrize("broken", [True, False])
def test_read_only_localized_commands(data_root: Path, broken: bool) -> None:
    data_root.mkdir(parents=True)
    file = data_root / "settings.json"
    absent = data_root / "offline"
    raw = b"\xff" if broken else Settings(Language.EN, download_directory=absent).encode()
    file.write_bytes(raw)
    before = file.stat().st_mtime_ns
    result = invoke(*COMMAND, "--help")
    assert result.returncode == 0
    assert ("Параметры" if broken else "Options") in result.stdout
    assert invoke(*MODULE, "--version").returncode == 0
    invalid = invoke(*MODULE, "--unexpected")
    assert invalid.returncode == 2 and ("Неверные" if broken else "Invalid") in invalid.stderr
    result = invoke(*MODULE)
    assert result.returncode == 2 and ("терминал" if broken else "terminal") in result.stderr
    assert list(data_root.iterdir()) == [file] and file.read_bytes() == raw
    assert file.stat().st_mtime_ns == before

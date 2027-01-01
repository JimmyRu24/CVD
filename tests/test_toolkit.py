"""Local-only minimal installation with no network and no unverified executables."""

import hashlib
import io
import os
import runpy
import shutil
import subprocess
import sys
import zipfile
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from cvd.media import binaries, toolkit
from cvd.media import source as provider
from cvd.media.binaries import Archive
from cvd.media.checkpoint import identity
from cvd.media.models import DownloadError
from cvd.network import Network


@pytest.mark.parametrize("encoding", ["cp1251", "cp1252"])
def test_minimal_redirected_prompt_is_utf8(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, encoding: str
) -> None:
    entry = Path(__file__).resolve().parents[1] / "packaging" / "entry.py"
    monkeypatch.setattr(binaries, "minimal", lambda: True)
    monkeypatch.setattr(binaries, "directory", lambda: tmp_path / "missing")
    monkeypatch.setattr(sys, "argv", ["CVD.exe", "--check-bundle"])
    data = io.BytesIO()
    with io.TextIOWrapper(data, encoding=encoding) as output, monkeypatch.context() as context:
        context.setattr(sys, "stdout", output)
        with pytest.raises(SystemExit) as result:
            runpy.run_path(str(entry), run_name="__main__")
        assert result.value.code == 2
        output.flush()
        text = data.getvalue().decode("utf-8")
    assert "Нужны два ZIP" in text and "Download these two ZIP" in text
    assert all(package.digest in text for package in (binaries.FFMPEG, binaries.DENO))
    assert not (tmp_path / "missing").exists()


def archive(root: Path, name: str, names: tuple[str, ...]) -> Archive:
    path = root / name
    files = []
    with zipfile.ZipFile(path, "x") as source:
        for tool in names:
            data = tool.encode()
            files.append((tool, hashlib.sha256(data).hexdigest()))
            source.writestr("bin/" + tool, data)
        source.writestr("../foreign.exe", b"ignored")
    return Archive(
        "1.2.3",
        "https://example.test/" + name,
        hashlib.sha256(path.read_bytes()).hexdigest(),
        tuple(files),
    )


@pytest.mark.parametrize(
    "fault", ["none", "archive", "file", "version", "missing", "occupied", "cancel"]
)
def test_local_install(
    tmp_path: Path, data_root: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    frozen = tmp_path / "bundle"
    frozen.mkdir()
    monkeypatch.setattr(sys, "_MEIPASS", str(frozen), raising=False)
    assert binaries.directory() == frozen / "cvd-media"
    with pytest.raises(ValueError):
        toolkit.install_local(tmp_path)
    (frozen / "CVD-MINIMAL").touch()
    source = tmp_path / "Мои архивы"
    source.mkdir()
    first = archive(source, "ff.zip", ("ffmpeg.exe", "ffprobe.exe"))
    last = archive(source, "js.zip", ("deno.exe",))
    if fault == "archive":
        (source / "js.zip").write_bytes(b"bad")
    if fault == "file":
        last = replace(last, files=(("deno.exe", "0" * 64),))
    if fault == "missing":
        (source / "js.zip").unlink()
    for module in (binaries, toolkit):
        monkeypatch.setattr(module, "FFMPEG", first)
        monkeypatch.setattr(module, "DENO", last)
    target = binaries.directory()
    assert target.is_relative_to(data_root)
    if fault == "occupied":
        target.mkdir(parents=True)
        (target / "other.dat").write_bytes(b"keep")
    executed = []

    def version(path: Path, version: str) -> None:
        assert path.read_bytes() == path.name.encode()
        assert version == "1.2.3"
        executed.append(path.name)
        if fault == "version":
            raise ValueError
        if fault == "cancel":
            raise KeyboardInterrupt

    monkeypatch.setattr(toolkit, "check_version", version)
    assert not toolkit.ready()
    if fault == "none":
        toolkit.install_local(source)
        assert toolkit.ready()
        assert executed == ["ffmpeg.exe", "ffprobe.exe", "deno.exe"]
        toolkit.install_local(source)
        assert len(executed) == 3
        (target / "deno.exe").write_bytes(b"damaged")
        assert not toolkit.ready()
        assert "SHA-256 mismatch  deno.exe" in str(binaries.issue(target, (first, last)))
        with pytest.raises(FileExistsError):
            toolkit.install_local(source)
        backup = target.with_name("backup")
        target.rename(backup)
        toolkit.install_local(source)
        assert toolkit.ready() and (backup / "deno.exe").read_bytes() == b"damaged"
        (target / "foreign.dll").touch()
        assert "Unexpected files" in str(binaries.issue(target, (first, last)))
        assert not toolkit.ready()
        (target / "ffmpeg.exe").unlink()
        assert "Missing file  ffmpeg.exe" in str(binaries.issue(target, (first, last)))
        toolkit.install(source, Network(), Event(), lambda _: None)
        assert toolkit.ready() and binaries.directory() != target
        assert (target / "foreign.dll").is_file()
        assert (backup / "deno.exe").read_bytes() == b"damaged"
    else:
        with pytest.raises((ValueError, FileNotFoundError, FileExistsError, KeyboardInterrupt)):
            toolkit.install_local(source)
        if fault == "occupied":
            assert (target / "other.dat").read_bytes() == b"keep"
        else:
            assert not target.exists()
        assert bool(executed) == (fault in {"version", "cancel"})
    assert not list(target.parent.glob(".install-*")) and not list(tmp_path.rglob("foreign.exe"))


def test_offline_deno_does_not_link_itself_into_the_user_profile(tmp_path: Path) -> None:
    if sys.platform != "win32" or not binaries.installed(binaries.DENO):
        pytest.skip("needs verified local Deno on Windows")
    engine = tmp_path / "deno.exe"
    shutil.copyfile(binaries.directory() / engine.name, engine)
    with patch.dict(
        os.environ, PATH="", DENO_DISABLE_NODE_SHIM="0", DENO_DIR=str(tmp_path / "cache")
    ):
        provider.isolate()
        result = subprocess.run(
            [
                engine,
                "run",
                "--no-remote",
                "--no-npm",
                "--no-config",
                "--no-lock",
                "--cached-only",
                "--no-code-cache",
                "-",
            ],
            input=b"console.log(7 * 6)",
            capture_output=True,
            timeout=20,
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    assert result.stdout.strip() == b"42"
    assert engine.stat().st_nlink == 1
    assert not list(tmp_path.rglob("node_compat_bin"))
    alias = tmp_path / "another.exe"
    alias.hardlink_to(engine)
    with pytest.raises(DownloadError):
        identity(engine)

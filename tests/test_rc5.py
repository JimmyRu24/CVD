"""Processing, encoder recovery, support and opt-in dependency installation."""

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import Input, Static

from cvd import build_config
from cvd.media import encoding, ffmpeg, tool_download, toolkit
from cvd.media.binaries import DENO
from cvd.media.models import DownloadError, Processing, Reason
from cvd.media.tool_download import Report, Status
from cvd.network import Network
from cvd.settings import Encoder, Language, Motion, Settings, SettingsStore
from cvd.tui import CvdApp
from cvd.tui.installer import Installer
from cvd.tui.widgets import Menu


def test_progress_records() -> None:
    reports: list[Processing] = []
    data = "out_time_us=3000000\nspeed= 1.5x\nprogress=continue\n"
    data += "out_time_us=N/A\nspeed=N/A\nprogress=end"
    ffmpeg.run_progress(
        [sys.executable, "-c", f"print({data!r})"], reports.append, Reason.ENCODE, "video", 12
    )
    start, end = reports
    assert start.fraction == 0.25 and start.speed == 1.5 and start.eta == 6
    assert end.fraction is end.speed is end.eta is None
    assert replace(start, duration=None).fraction is None
    assert "-progress" in ffmpeg.base_command()


@pytest.mark.parametrize("reason", [Reason.ENCODE, Reason.SPACE, Reason.CANCELLED])
def test_device_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reason: Reason) -> None:
    monkeypatch.setattr(encoding, "available", lambda backend: backend == Encoder.NVENC)
    tmp_path = tmp_path / "stage"
    tmp_path.mkdir()
    output = tmp_path / "test.mp4"
    attempts = []

    def command(target: Path, backend: Encoder) -> list[str]:
        attempts.append(backend)
        assert not target.exists()
        if backend == Encoder.NVENC:
            target.write_bytes(b"partial")
            raise DownloadError(reason)
        target.write_bytes(b"complete")
        return [sys.executable, "-c", "pass"]

    reports: list[Processing] = []
    if reason == Reason.ENCODE:
        ffmpeg.execute(command, output, reports.append, "video", 12, Encoder.AUTO)
        assert attempts == [Encoder.NVENC, Encoder.CPU]
        assert reports[-1].encoder == "fallback" and output.read_bytes() == b"complete"
        assert list(tmp_path.iterdir()) == [output]
    else:
        with pytest.raises(DownloadError) as err:
            ffmpeg.execute(command, output, reports.append, "video", 12, Encoder.AUTO)
        assert err.value.reason == reason and attempts == [Encoder.NVENC]
        assert not list(tmp_path.iterdir())
    assert encoding.choose(Encoder.AUTO, False) == Encoder.CPU
    with pytest.raises(DownloadError) as err:
        encoding.choose(Encoder.QSV, True)
    assert err.value.reason == Reason.ENCODER


def test_settings_four(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    values = json.loads(Settings().encode())
    del values["encoder"]
    values["schema_version"] = 4
    raw = json.dumps(values).encode()
    path.write_bytes(raw)
    store = SettingsStore(path)
    current = store.load()
    assert current.encoder == Encoder.AUTO and not store.problem and path.read_bytes() == raw
    store.save(replace(current, encoder=Encoder.CPU))
    assert SettingsStore(path).load().encoder == Encoder.CPU
    assert any(p.read_bytes() == raw for p in tmp_path.iterdir() if p != path)


@pytest.mark.parametrize("language", [Language.RU, Language.EN])
def test_support(monkeypatch: pytest.MonkeyPatch, configured: Settings, language: Language) -> None:
    url = "https://boosty.to/jimmy2/donate"
    opened: list[str] = []
    notices: list[str] = []
    clock = 100.0
    monkeypatch.setattr("cvd.tui.screen.os.startfile", opened.append, raising=False)
    monkeypatch.setattr("cvd.tui.screen.monotonic", lambda: clock)

    def unavailable(target: str) -> None:
        assert target == url
        raise OSError("no browser")

    async def run() -> None:
        nonlocal clock
        app = CvdApp()
        async with app.run_test(size=(110, 34)) as pilot:
            app.accept(replace(configured, motion=Motion.OFF, language=language))
            monkeypatch.setattr(app, "notify", lambda text, **kw: notices.append(text))
            await pilot.press("end", "enter")
            menu = app.screen.query_one(Menu)
            assert any(c in menu.render().plain for c in ("♡", "♥")) and menu.heart == 1
            label = "Поддержать проект" if language == Language.RU else "Support the project"
            assert label in menu.render().plain
            assert url == build_config.SUPPORT_URL and opened == [url]
            for delay in (1.0, 0.2, 0.2, 0.2, 0.2, 0.2):
                clock += delay
                await pilot.press("enter")
            assert opened == [url] and not notices
            clock += 2
            await pilot.press("enter")
            assert opened == [url, url]
            monkeypatch.setattr("cvd.tui.screen.os.startfile", unavailable)
            clock += 2
            await pilot.press("enter", "enter")
            assert notices == [app.t("ui.support_error")]
            monkeypatch.setattr(build_config, "SUPPORT_URL", None)
            clock += 2
            await pilot.press("enter")
            assert notices[-1] == app.t("ui.support_off")
            await pilot.press("up")
            assert menu.heart == 0

    asyncio.run(run())


def test_setup(monkeypatch: pytest.MonkeyPatch, data_root: Path) -> None:
    calls: list[Path | None] = []

    def install(folder: Path | None, network: Network, stop: Event, notify: Report) -> None:
        calls.append(folder)
        if folder is None:
            notify(Status("download", "test.zip", 12, 24))
            assert stop.wait(4)
            raise DownloadError(Reason.CANCELLED)

    monkeypatch.setattr(toolkit, "install", install)

    async def run() -> None:
        app = Installer(False)
        async with app.run_test() as pilot:
            await pilot.press("enter")
            assert not calls and app.mode == "confirm"
            await pilot.press("enter")
            await pilot.pause(0.12)
            assert "50%" in str(app.query_one(Static).render())
            await pilot.press("escape")
            await pilot.pause(0.12)
            assert app.note == "stop" and app.mode == "menu" and calls == [None]
            await pilot.press("down", "enter")
            app.query_one(Input).value = str(data_root)
            await pilot.press("enter")
        assert app.return_value and calls == [None, data_root]

    asyncio.run(run())


def test_download_retry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    events: list[Status] = []

    def fail(*args: object) -> None:
        raise TimeoutError

    monkeypatch.setattr(tool_download, "fetch", fail)
    monkeypatch.setattr("cvd.media.tool_download.time.sleep", lambda delay: None)
    with pytest.raises(TimeoutError):
        tool_download.download(DENO, tmp_path, Network(), events.append)
    assert [s.attempt for s in events] == [1, 2, 3]
    assert tool_download.trusted(DENO.url) == DENO.url
    for url in [
        "http://github.com/x",
        "https://github.com.invalid/x",
        "https://a@github.com/x",
        "file:///test",
    ]:
        with pytest.raises(ValueError):
            tool_download.trusted(url)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows bootstrap")
@pytest.mark.parametrize("found", [None, "vcruntime140.dll", "vcruntime140_1.dll"])
def test_missing_runtime(tmp_path: Path, found: str | None) -> None:
    import os
    import shutil
    import subprocess

    base = Path(os.environ["SYSTEMROOT"]) / "System32"
    fake = tmp_path / "System32"
    fake.mkdir()
    if found:
        (fake / found).touch()
    target = tmp_path / "Start-CVD.cmd"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "packaging" / target.name, target)
    env = {**os.environ, "SYSTEMROOT": str(tmp_path)}
    env.pop("PROCESSOR_ARCHITEW6432", None)
    run = subprocess.run(
        [base / "cmd.exe", "/d", "/c", target.name],
        input=b"\r\n",
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=10,
    )
    assert run.returncode == 3 and b"vc_redist.x64.exe" in run.stdout


def test_copy_existing_mp3(tmp_path: Path) -> None:
    import subprocess

    from cvd.media.binaries import FFMPEG, directory, installed
    from cvd.media.models import Plan, Quality, Stream, Update

    if not installed(FFMPEG):
        pytest.skip("needs local FFmpeg")
    song = tmp_path / "source.mp3"
    subprocess.run(
        [
            directory() / "ffmpeg.exe",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-t",
            "2",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            song,
        ],
        timeout=16,
        check=True,
    )
    plan = Plan(Quality(Stream(0, "1", "mp3", "", "mp3")), "mp3", audio_only=True, mp3_rate=192)
    events: list[Update] = []
    result = ffmpeg.process(plan, [song], tmp_path / "result.mp3", events.append)
    assert result.kbps == 192
    assert {u.processing.operation for u in events if u.processing} == {"remux", "verify"}

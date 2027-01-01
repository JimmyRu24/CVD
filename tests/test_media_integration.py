"""Real, offline HTTP transfers. The server exposes generated samples only."""

import asyncio
import multiprocessing
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, AnyStr

from cvd.tui.queue import QueuePanel
from cvd.tui.session import Item

if TYPE_CHECKING:
    from _typeshed import SupportsRead, SupportsWrite
from urllib.parse import quote

import pytest

from cvd.download_cli import Console
from cvd.media import engine, ffmpeg
from cvd.media.binaries import FFMPEG, directory, installed
from cvd.media.models import DownloadError, Progress, Reason, Request, Result, Stage
from cvd.settings import Language, Settings, SettingsStore
from cvd.tui import CvdApp
from cvd.tui.download import DownloadPanel
from cvd.tui.transfer import View


@pytest.fixture(scope="module")
def gates() -> dict[str, threading.Event]:
    return {}


@pytest.fixture(scope="module")
def server(
    tmp_path_factory: pytest.TempPathFactory, gates: dict[str, threading.Event]
) -> Iterator[str]:
    if not installed(FFMPEG):
        pytest.skip("Prepare FFmpeg and FFprobe with tools/setup_media_dependencies.py")
    root = tmp_path_factory.mktemp("samples")

    def make(*args: str) -> None:
        subprocess.run(
            [directory() / "ffmpeg.exe", "-v", "error", "-nostdin", "-n", *args],
            cwd=root,
            check=True,
            timeout=30,
        )

    sources = (
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x180:rate=25",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440",
        "-t",
        "2",
    )
    make(*sources, "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", "Мой тест.mp4")
    make(
        "-i",
        "Мой тест.mp4",
        "-map",
        "0",
        "-c",
        "copy",
        "-f",
        "dash",
        "-seg_duration",
        "1",
        "split.mpd",
    )
    # This second manifest deliberately has no reachable video fragments.
    # An audio-only request must still complete without trying to fetch them.
    manifest = (root / "split.mpd").read_text(encoding="utf-8")
    (root / "audio.mpd").write_text(
        manifest.replace('<Representation id="0"', '<Representation id="99"'),
        encoding="utf-8",
    )
    make(*sources, "-c:v", "libvpx-vp9", "-speed", "6", "-c:a", "libopus", "original.webm")
    make("-i", "Мой тест.mp4", "-an", "-c:v", "copy", "-movflags", "+faststart", "silent.mp4")

    assert '<Representation id="99"' in (root / "audio.mpd").read_text(encoding="utf-8")

    shutil.copyfile(root / "Мой тест.mp4", root / "slow.mp4")

    for name in ("first", "second", "third"):
        shutil.copyfile(root / "Мой тест.mp4", root / f"{name}.mp4")

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/chunk-stream1-") and "audio_missing" in gates:
                self.send_error(404)
                return
            if self.path == "/renew.html":
                previous = gates.setdefault("seen_page", threading.Event())
                expires = "4102444800" if previous.is_set() else "1000000000"
                previous.set()
                body = (
                    "<html><title>Aurora</title><body><video controls>"
                    f'<source src="/first.mp4?expire={expires}" type="video/mp4">'
                    "</video></body></html>"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/first.mp4?expire="):
                gates.setdefault(self.path, threading.Event()).set()
            if self.path.startswith("/chunk-stream0-") and "stall" in gates:
                gates.pop("stall").wait(16)
            if self.path.startswith("/init-stream0") and "cut" in gates:
                assert "init" not in gates
                gates["init"] = threading.Event()
            if self.path.startswith("/chunk-stream0-00001") and "cut" in gates:
                for i in range(5):
                    if str(i) not in gates:
                        gates[str(i)] = threading.Event()
                        if i == 0 or "always" in gates:
                            return
                        if "cancel_retry" in gates:
                            gates["cancel_retry"].set()
                            gates["release"].wait(8)
                            return
                        break
            super().do_GET()

        def copyfile(
            self, source: "SupportsRead[AnyStr]", outputfile: "SupportsWrite[AnyStr]"
        ) -> None:
            gate = gates.get(self.path)
            if gate:
                try:
                    outputfile.write(source.read(16384))
                    gate.wait(60)
                    super().copyfile(source, outputfile)
                except ConnectionError:
                    pass
                return
            if self.path != "/slow.mp4":
                return super().copyfile(source, outputfile)
            try:
                while data := source.read(2048):
                    outputfile.write(data)
                    threading.Event().wait(0.18)
            except ConnectionError:
                pass

        def log_message(self, format: str, *args: object) -> None:
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(root)))
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}/"
    finally:
        http.shutdown()
        thread.join(5)
        http.server_close()


def invoke(*args: str, module: bool = False) -> subprocess.CompletedProcess[str]:
    launcher = (
        [sys.executable, "-m", "cvd"]
        if module
        else [str(Path(sys.executable).with_name("cvd.exe"))]
    )
    return subprocess.run(
        [*launcher, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=40,
        check=False,
    )


def test_cli_real_file_and_read_only_list(server: str, data_root: Path, tmp_path: Path) -> None:
    url = server + quote("Мой тест.mp4") + "?token=private51"
    info = invoke(url, "--list", module=True)
    assert info.returncode == 0 and "180p" in info.stdout and "25 FPS" in info.stdout
    assert not data_root.exists()
    folder = tmp_path / "Готовые файлы"
    folder.mkdir()
    store = SettingsStore(data_root / "settings.json")
    store.load()
    store.save(Settings(Language.EN, download_directory=folder))
    previous = store.path.read_bytes()
    for args, ext, expected in (
        (("-q", "180p"), "mp4", {"video": "h264", "audio": "aac"}),
        (("--audio", "-q", "320"), "mp3", {"audio": "mp3"}),
        (("-a", "--original"), "m4a", {"audio": "aac"}),
    ):
        result = invoke(url, *args, module=ext == "mp3")
        assert result.returncode == 0, result.stderr
        assert "Saved" in result.stdout and "Verifying" in result.stderr
        assert "\x1b" not in result.stderr and "private51" not in result.stdout + result.stderr
        file = folder / f"Мой тест.{ext}"
        data = ffmpeg.probe(file)
        assert {k: s["codec_name"] for k, s in ffmpeg.tracks(data).items()} == expected
        assert abs(float(data["format"]["duration"]) - 2) < 0.2
        if ext == "mp3":
            assert 310000 < float(data["format"]["bit_rate"]) < 340000
    video = folder / "Мой тест.mp4"
    raw = video.read_bytes()
    duplicate = invoke(url, "-q", "best")
    assert duplicate.returncode == 2 and "exists" in duplicate.stderr
    assert raw == video.read_bytes() and len(list(folder.iterdir())) == 3
    assert store.path.read_bytes() == previous
    log = (data_root / "logs" / "cvd.log").read_text("utf8")
    assert "private51" not in log and "http" not in log and "Мой тест" not in log


class Compatible(Console):
    def transcode(self) -> bool:
        return True


def test_retry_reextracts_expired_stream(
    server: str, gates: dict[str, threading.Event], tmp_path: Path
) -> None:
    from cvd.media.checkpoint import Control

    request = Request(server + "renew.html", quality="best", original=True)
    control = Control()
    try:
        with pytest.raises(DownloadError, match=Reason.EXPIRED.value):
            engine.run(request, tmp_path, Compatible(Language.EN, False), lambda _: None, control)
        assert gates["seen_page"].is_set()
        assert "/first.mp4?expire=1000000000" not in gates
        assert "/first.mp4?expire=4102444800" not in gates
        control.retry = True
        result = engine.run(
            request, tmp_path, Compatible(Language.EN, False), lambda _: None, control
        )
        assert isinstance(result, Result) and result.size > 0
        assert gates["/first.mp4?expire=4102444800"].is_set()
        assert set(ffmpeg.tracks(ffmpeg.probe(result.path))) == {"video", "audio"}
    finally:
        for key in ("seen_page", "/first.mp4?expire=1000000000", "/first.mp4?expire=4102444800"):
            gates.pop(key, None)


@pytest.mark.parametrize(
    ("resource", "original", "suffix", "video", "audio"),
    [
        ("split.mpd", False, ".mp4", "h264", "aac"),
        ("original.webm", True, ".webm", "vp9", "opus"),
        ("original.webm", False, ".mp4", "h264", "aac"),
        ("silent.mp4", False, ".mp4", "h264", None),
    ],
)
def test_actual_tracks(
    server: str,
    tmp_path: Path,
    resource: str,
    original: bool,
    suffix: str,
    video: str,
    audio: str | None,
) -> None:
    events: list[Progress] = []
    request = Request(server + resource, quality="best", original=original)
    result = engine.run(request, tmp_path, Compatible(Language.EN, False), events.append)
    assert isinstance(result, Result) and result.path.suffix == suffix and result.size > 0
    tracks = ffmpeg.tracks(ffmpeg.probe(result.path))
    assert (
        tracks["video"]["codec_name"] == video
        and tracks.get("audio", {}).get("codec_name") == audio
    )
    assert tracks["video"]["height"] == 180 and tracks["video"]["avg_frame_rate"] == "25/1"
    stages = [event.update.stage for event in events]
    assert stages[-2:] == [Stage.VERIFY, Stage.DONE]
    assert len({event.job.id for event in events}) == 1 and result.job == events[-1].job
    assert (Stage.ENCODE in stages) == (resource == "original.webm" and not original)
    if resource == "split.mpd":
        assert stages.index(Stage.VIDEO) < stages.index(Stage.AUDIO) < stages.index(Stage.MERGE)
    assert any(event.update.downloaded for event in events)
    assert not list(tmp_path.glob(".cvd-*"))


def test_cli_keeps_split_video_and_can_retry(
    server: str,
    tmp_path: Path,
    gates: dict[str, threading.Event],
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = Compatible(Language.EN, False)
    request = Request(server + "split.mpd", quality="best")
    gates["audio_missing"] = threading.Event()
    try:
        with pytest.raises(DownloadError) as err:
            engine.run(request, tmp_path, client, lambda _: None)
    finally:
        gates.pop("audio_missing")
    saved = err.value.video
    assert saved and saved.is_file()
    client.error(request, err.value)
    assert str(saved) in capsys.readouterr().err
    assert set(ffmpeg.tracks(ffmpeg.probe(saved))) == {"video"}
    original = saved.read_bytes()
    result = engine.run(request, tmp_path, client, lambda _: None)
    assert isinstance(result, Result)
    assert set(ffmpeg.tracks(ffmpeg.probe(result.path))) == {"video", "audio"}
    assert saved.read_bytes() == original and not list(tmp_path.glob(".cvd-*"))


def test_original_opus(server: str, tmp_path: Path) -> None:
    result = engine.run(
        Request(server + "original.webm", audio=True, original=True),
        tmp_path,
        Console(Language.EN, False),
        lambda _: None,
    )
    assert isinstance(result, Result) and result.path.suffix == ".opus"
    tracks = ffmpeg.tracks(ffmpeg.probe(result.path))
    assert set(tracks) == {"audio"} and tracks["audio"]["codec_name"] == "opus"


def test_cancel_in_transfer(server: str, tmp_path: Path) -> None:
    stop = threading.Event()
    updates: list[Stage] = []

    def report(event: Progress) -> None:
        updates.append(event.update.stage)
        if event.update.stage == Stage.VIDEO:
            stop.set()

    with pytest.raises(DownloadError) as caught:
        engine.run(
            Request(server + "split.mpd", quality="best"),
            tmp_path,
            Console(Language.EN, False),
            report,
            stop,
        )
    assert caught.value.reason is Reason.CANCELLED
    assert updates[-1] == Stage.CANCELLED and Stage.DONE not in updates
    assert not list(tmp_path.glob(".cvd-*")) and not list(tmp_path.glob("*.mp4"))


def test_dash_audio_ignores_video_fragments(server: str, tmp_path: Path) -> None:
    events: list[Progress] = []
    result = engine.run(
        Request(server + "audio.mpd", audio=True, original=True),
        tmp_path,
        Console(Language.EN, False),
        events.append,
    )
    assert isinstance(result, Result)
    assert result.path.suffix == ".m4a"
    assert set(ffmpeg.tracks(ffmpeg.probe(result.path))) == {"audio"}
    assert all(item.update.stage != Stage.VIDEO for item in events)


def test_wrong_quality_and_no_audio(server: str, configured: Settings) -> None:
    missing = invoke(server + "silent.mp4", "--quality", "720")
    assert missing.returncode == 2 and "--list" in missing.stderr
    audio = invoke(server + "silent.mp4", "--audio", "--original")
    assert audio.returncode == 1 and "звуковой дорожки" in audio.stderr
    assert configured.download_directory and not list(configured.download_directory.iterdir())


@pytest.mark.parametrize("mode", ["video", "audio", "cancel"])
def test_real_tui(server: str, configured: Settings, mode: str) -> None:
    async def check() -> Result | None:
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:
            if mode == "audio":
                await pilot.press("down")
            await pilot.press("enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = server + (
                "slow.mp4" if mode == "cancel" else quote("Мой тест.mp4")
            )
            await pilot.press("enter")

            async def wait(view: View) -> None:
                for _ in range(400):
                    if panel.view == view:
                        return
                    assert panel.view != View.FAILED, panel.failure
                    await pilot.pause(0.05)
                pytest.fail(f"{view} timeout at {panel.view}")

            await wait(View.AUDIO if mode == "audio" else View.VIDEO)
            assert not bool(app.animation.busy)
            if mode != "audio":
                assert "180p" in panel.body.render().plain
                await pilot.press("down")
            await pilot.press("enter")
            if mode == "cancel":
                for _ in range(300):
                    if panel.update.downloaded:
                        break
                    assert str(panel.view) == View.WORK, panel.failure
                    await pilot.pause(0.05)
                assert panel.update.downloaded and bool(app.animation.busy)
                before = app.animation.pose.angle
                await pilot.press("x")
                assert str(panel.view) == View.CONFIRM and panel.selected == 0
                await pilot.pause(0.35)
                assert before != app.animation.pose.angle
                await pilot.press("escape")
                assert panel.view == View.WORK
                await pilot.press("x", "down", "enter")
                await wait(View.CANCELLED)
                assert not bool(app.animation.busy) and not app.session.active
                return None
            await wait(View.DONE)
            assert panel.result and not bool(app.animation.busy)
            assert panel.result.path.name in panel.body.render().plain
            return panel.result

    result = asyncio.run(check())
    folder = configured.download_directory
    assert folder
    if mode == "cancel":
        assert not list(folder.iterdir())
        return
    assert result and result.path.parent == folder and result.size == result.path.stat().st_size
    data = ffmpeg.probe(result.path)
    assert abs(float(data["format"]["duration"]) - 2) < 0.2
    codecs = {k: s["codec_name"] for k, s in ffmpeg.tracks(data).items()}
    if mode == "audio":
        assert result.path.suffix == ".mp3" and codecs == {"audio": "mp3"}
        assert 310000 < float(data["format"]["bit_rate"]) < 340000
    else:
        assert result.path.suffix == ".mp4" and codecs == {"video": "h264", "audio": "aac"}
    print(mode, result.size, codecs, data["format"]["duration"])


def test_parallel_tui(
    server: str, gates: dict[str, threading.Event], configured: Settings, data_root: Path
) -> None:
    folder = configured.download_directory
    assert folder
    store = SettingsStore(data_root / "settings.json")
    store.load()
    store.save(replace(configured, concurrent_downloads=2))
    before = {child.pid for child in multiprocessing.active_children()}

    def folders() -> set[Path]:
        assert folder
        return set(folder.glob(".cvd-*"))

    async def run() -> list[Item]:
        app = CvdApp()
        session = app.session
        added: list[Item] = []
        async with app.run_test(size=(120, 40)) as pilot:

            async def until(predicate: Callable[[], bool]) -> None:
                async with asyncio.timeout(35):
                    while not predicate():
                        assert not any(i.failure and i.view == View.FAILED for i in added)
                        await pilot.pause(0.05)

            try:
                for name in ("first", "second", "third"):
                    await pilot.press("home")
                    if name == "second":
                        await pilot.press("down")
                    await pilot.press("enter")
                    panel = app.screen.query_one(DownloadPanel)
                    path = f"/{name}.mp4"
                    panel.editor.value = server + path[1:]
                    await pilot.press("enter")
                    assert panel.item
                    item = panel.item
                    added.append(item)
                    await until(lambda: added[-1].view in (View.AUDIO, View.VIDEO))
                    if name != "third":
                        gates[path] = threading.Event()
                    await pilot.press("enter")
                    if name == "third":
                        await until(
                            lambda: added[-1].view == View.QUEUED and added[-1].operation is None
                        )
                    else:
                        await until(lambda: bool(added[-1].update.downloaded))
                    await pilot.press("escape")
                    assert app.screen.query_one(QueuePanel).selected == item.id
                    if name != "third":
                        await pilot.press("escape")
                first, second, third = added
                assert session.active == {first, second} and list(session.waiting) == [third]
                assert first.update.stage == Stage.VIDEO and second.update.stage == Stage.AUDIO
                assert all(0 < (i.update.downloaded or 0) <= 16384 for i in session.active)
                dirs = await asyncio.to_thread(folders)
                assert len(dirs) == 2 and len({i.id for i in added}) == 3
                print(
                    "Concurrent jobs",
                    [(i.update.stage.value, i.update.downloaded) for i in session.active],
                    "waiting",
                    len(session.waiting),
                    "workspaces",
                    len(dirs),
                )
                await pilot.press("home", "x", "down", "enter")
                await until(lambda: first.finished and third not in session.waiting)
                assert (
                    first.view == View.CANCELLED and second in session.active and app.animation.busy
                )
                assert len(dirs & await asyncio.to_thread(folders)) == 1
                gates["/first.mp4"].set()
                await until(lambda: third.finished)
                assert third.result and second in session.active
                gates["/second.mp4"].set()
                await until(lambda: second.finished)
                assert second.result and not session.active and not bool(app.animation.busy)
                return added
            finally:
                for gate in gates.values():
                    gate.set()
                gates.clear()

    first, second, third = asyncio.run(run())
    assert not first.result and not folders() and second.result and third.result
    assert set(folder.iterdir()) == {second.result.path, third.result.path}
    for result, expected in [
        (second.result, {"audio": "mp3"}),
        (third.result, {"video": "h264", "audio": "aac"}),
    ]:
        data = ffmpeg.probe(result.path)
        assert {k: s["codec_name"] for k, s in ffmpeg.tracks(data).items()} == expected
        assert abs(float(data["format"]["duration"]) - 2) < 0.2
        print(result.path.name, result.size, expected, data["format"]["duration"])
    assert {child.pid for child in multiprocessing.active_children()} <= before


def test_slow_dash_fragment(server: str, gates: dict[str, threading.Event], tmp_path: Path) -> None:
    gates["stall"] = threading.Event()
    result = engine.run(
        Request(server + "split.mpd", quality="best"),
        tmp_path,
        Compatible(Language.EN, False),
        lambda _: None,
    )
    assert "stall" not in gates
    assert isinstance(result, Result)
    assert set(ffmpeg.tracks(ffmpeg.probe(result.path))) == {"video", "audio"}


def test_cut_dash_fragment(server: str, gates: dict[str, threading.Event], tmp_path: Path) -> None:
    gates["cut"] = threading.Event()
    try:
        result = engine.run(
            Request(server + "split.mpd", quality="best"),
            tmp_path,
            Compatible(Language.EN, False),
            lambda _: None,
        )
        assert "init" in gates and "1" in gates and "2" not in gates
        assert isinstance(result, Result)
        assert set(ffmpeg.tracks(ffmpeg.probe(result.path))) == {"video", "audio"}
    finally:
        for key in ("cut", "init", "0", "1"):
            gates.pop(key, None)


def test_dash_retry_limit(server: str, gates: dict[str, threading.Event], tmp_path: Path) -> None:
    gates.update(cut=threading.Event(), always=threading.Event())
    try:
        with pytest.raises(DownloadError):
            engine.run(
                Request(server + "split.mpd", quality="best"),
                tmp_path,
                Compatible(Language.EN, False),
                lambda _: None,
            )
        assert "3" in gates and "4" not in gates
    finally:
        for key in ("cut", "always", "init", "0", "1", "2", "3", "4"):
            gates.pop(key, None)


@pytest.mark.parametrize("persistent", [False, True])
def test_cancel_blocked_retry(
    server: str, gates: dict[str, threading.Event], tmp_path: Path, persistent: bool
) -> None:
    from cvd.media.checkpoint import Control

    stop = Control() if persistent else threading.Event()
    release = threading.Event()
    output = tmp_path / "output"
    output.mkdir()
    gates.update(cut=threading.Event(), cancel_retry=stop, release=release)
    updates: list[Stage] = []
    try:
        with pytest.raises(DownloadError) as error:
            engine.run(
                Request(server + "split.mpd", quality="best"),
                output,
                Compatible(Language.EN, False),
                lambda p: updates.append(p.update.stage),
                stop,
            )
        assert error.value.reason == Reason.CANCELLED
        assert "1" in gates and "2" not in gates
        assert updates[-1] == Stage.CANCELLED and Stage.DONE not in updates
        assert not list(output.iterdir())
    finally:
        release.set()
        for key in ("cut", "init", "0", "1", "cancel_retry", "release"):
            gates.pop(key, None)

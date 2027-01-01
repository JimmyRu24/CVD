"""Controlled HTTP origin and process boundaries for the persistent TUI."""

import asyncio
import importlib
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from cvd.history import History, details
from cvd.media import ffmpeg
from cvd.media.binaries import directory
from cvd.media.checkpoint import receipt
from cvd.media.http_stream import transfer_http
from cvd.media.models import DownloadError, Reason, Stage
from cvd.settings import Settings, SettingsStore
from cvd.tui import CvdApp
from cvd.tui.download import DownloadPanel
from cvd.tui.history import HistoryPanel
from cvd.tui.queue import QueuePanel
from cvd.tui.transfer import View


class Origin:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.mode = "ok"
        self.finish_after_gate = False
        self.url = ""
        self.requests: list[tuple[str, str, str, str, int]] = []
        self.gates: dict[str, threading.Event] = {}


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    path = tmp_path_factory.mktemp("wire") / "source.mp4"
    subprocess.run(
        [
            directory() / "ffmpeg.exe",
            "-v",
            "error",
            "-nostdin",
            "-n",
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
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            path,
        ],
        check=True,
        timeout=25,
    )
    return path.read_bytes()


@pytest.fixture
def origin(sample: bytes) -> Iterator[Origin]:
    wire = Origin(sample)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            key = urlsplit(self.path).path
            header = self.headers.get("Range", "")
            agent = self.headers.get("User-Agent", "")
            validator = self.headers.get("If-Range", "")
            start = int(header[6:].split("-")[0]) if header.startswith("bytes=") else 0
            payload = wire.data
            mode = wire.mode
            status = 206 if header else 200
            if mode == "200":
                start, status = 0, 200
            elif mode == "416":
                self.send_error(416)
                return
            role = "probe" if "Lavf" in agent or not header else "stream"
            part = payload[start:]
            gate = wire.gates.get(key) if role == "stream" and not start else None
            wire.requests.append((key, role, header, validator, len(part) if not gate else 16384))
            if mode == "probe-error" and "Lavf" in agent:
                self.send_error(404)
                return
            if mode == "rate" or (mode == "forbidden" and role == "stream"):
                self.send_response(429 if mode == "rate" else 403)
                self.send_header("Retry-After", "37")
                self.send_header("Set-Cookie", "private09")
                self.end_headers()
                return
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(part)))
            self.send_header("ETag", '"new"' if mode == "changed" else '"stable"')
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header(
                    "Content-Range",
                    f"bytes {start + int(mode == 'wrong')}-{len(payload) - 1}/"
                    f"{len(payload) + int(mode == 'total')}",
                )
            self.end_headers()
            try:
                if role == "stream" and mode == "reset":
                    self.wfile.write(part[: max(0, 4 * 1024**2 - start)])
                    time.sleep(0.1)
                    self.connection.setsockopt(
                        socket.SOL_SOCKET,
                        socket.SO_LINGER,
                        struct.pack("HH" if sys.platform == "win32" else "ii", 1, 0),
                    )
                    self.close_connection = True
                    self.rfile.close()
                    self.connection.close()
                    return
                if role == "stream" and mode == "cut":
                    self.wfile.write(part[: max(0, 16384 - start)])
                    self.close_connection = True
                    return
                if gate:
                    self.wfile.write(part[:16384])
                    gate.wait(60)
                    if wire.finish_after_gate:
                        self.wfile.write(part[16384:])
                    return
                self.wfile.write(part)
            except ConnectionError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    wire.url = f"http://127.0.0.1:{server.server_port}/"
    try:
        yield wire
    finally:
        for gate in wire.gates.values():
            gate.set()
        server.shutdown()
        thread.join(5)
        server.server_close()


@pytest.mark.parametrize("mode", ["wrong", "total", "changed", "200", "416", "missing", "corrupt"])
def test_reject_unsafe_resume(origin: Origin, mode: str, tmp_path: Path) -> None:
    import hashlib

    path = tmp_path / "part"
    path.write_bytes(origin.data[:8192])
    url = origin.url + "test.mp4"
    point = replace(
        receipt(path),
        complete=False,
        total=len(origin.data),
        etag='"stable"',
        endpoint=hashlib.sha256(url.encode()).hexdigest(),
    )
    origin.mode = mode
    if mode == "missing":
        path.unlink()
    if mode == "corrupt":
        path.write_bytes(b"x" * 8192)
    old = path.read_bytes() if path.exists() else None
    module = importlib.import_module("yt_dlp")
    with (
        module.YoutubeDL({"proxy": "", "quiet": True, "cachedir": False, "retries": 0}) as session,
        pytest.raises(DownloadError) as exc,
    ):
        transfer_http(session, {"url": url}, Stage.VIDEO, path, point, lambda _: None)
    assert exc.value.reason == Reason.RESUME
    assert (path.read_bytes() if path.exists() else None) == old
    if mode in ("missing", "corrupt"):
        assert not origin.requests


@pytest.mark.parametrize("crash", [False, True, "reset"])
def test_new_process(
    origin: Origin, configured: Settings, crash: bool | str, data_root: Path
) -> None:
    reset = crash == "reset"
    if reset:
        origin.data += struct.pack(">I", 6 * 1024**2 + 8) + b"free" + bytes(6 * 1024**2)
        origin.mode = "reset"
    else:
        origin.gates["/first.mp4"] = threading.Event()
    script = Path(__file__).with_name("resume_client.py")

    def launch(mode: str, marker: str = "", kill: bool = False) -> None:
        with subprocess.Popen(
            [sys.executable, script, mode, origin.url],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as proc:
            try:
                if marker:
                    limit = time.monotonic() + 40
                    while (
                        not Path(marker).exists()
                        and proc.poll() is None
                        and time.monotonic() < limit
                    ):
                        threading.Event().wait(0.04)
                    if Path(marker).exists():
                        if kill:
                            proc.kill()
                        else:
                            assert len(origin.requests) == count
                            Path("go").touch()
                stdout, _ = proc.communicate(timeout=40)
                assert proc.returncode == 0 or (kill and Path(marker).exists()), stdout.decode(
                    errors="replace"
                )[-1700:]
            finally:
                if proc.poll() is None:
                    proc.kill()

    count = 0
    if reset:
        launch("disconnect")
        origin.mode = "ok"
    else:
        launch("crash" if crash else "begin", "kill-ready" if crash else "", bool(crash))
    count = len(origin.requests)
    if not reset:
        origin.gates["/first.mp4"].set()
    for path in data_root.glob("queue.db*"):
        assert (
            b"private62" not in path.read_bytes() and origin.url.encode() not in path.read_bytes()
        )
    assert not (data_root / "history.db").exists()
    launch("retry" if reset else "recover" if crash else "resume", "prompt")
    (item,) = History(data_root / "history.db").page().rows
    assert item.kind == "video" and not details(item).url and item.facts.width == 320
    streams = [r for r in origin.requests if r[1] == "stream"]
    print("crash", crash, "probes", count - 1, "streams", streams)
    assert len(streams) == (5 if reset else 2) and streams[0][2] == "bytes=0-"
    if reset:
        assert all(r[1] == "probe" for r in origin.requests[count:-1])
        assert origin.requests[-1] == streams[-1]
        assert all(r[2:4] == ("bytes=4194304-", '"stable"') for r in streams[1:4])
    else:
        assert len(origin.requests) == count + 1
    offset = 4 * 1024**2 if reset else 8192
    assert streams[-1][2:] == (f"bytes={offset}-", '"stable"', len(origin.data) - offset)
    folder = configured.download_directory
    assert folder
    (result,) = folder.iterdir()
    assert result.read_bytes() == origin.data and set(ffmpeg.tracks(ffmpeg.probe(result))) == {
        "audio",
        "video",
    }


def test_pause_slots(origin: Origin, configured: Settings, data_root: Path) -> None:
    store = SettingsStore(data_root / "settings.json")
    store.load()
    store.save(replace(configured, concurrent_downloads=2))
    for name in ("first", "second"):
        origin.gates["/" + name + ".mp4"] = threading.Event()

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:

            async def until(check: Callable[[], bool]) -> None:
                async with asyncio.timeout(25):
                    while not check():
                        assert not any(i.failure for i in app.session.items.values())
                        await pilot.pause(0.05)

            for name in ("first", "second", "third"):
                await pilot.press("home", "enter")
                panel = app.screen.query_one(DownloadPanel)
                panel.editor.value = origin.url + name + ".mp4"
                await pilot.press("enter")
                await until(lambda: app.screen.query_one(DownloadPanel).view == View.VIDEO)
                await pilot.press("enter")
                await until(
                    lambda: (
                        app.screen.query_one(DownloadPanel).view == View.QUEUED
                        or app.screen.query_one(DownloadPanel).update.resumable
                    )
                )
                await pilot.press("escape")
                if name != "third":
                    await pilot.press("escape")
            first, second, third = app.session.items.values()
            assert third.view == View.QUEUED
            await pilot.press("home", "p")
            await until(lambda: first.view == View.PAUSED and third.finished)
            assert (
                len(app.session.active) == 1 and second in app.session.active and app.animation.busy
            )
            assert first.operation is None and third.result
            work = first.transfer.stop.work
            folder = configured.download_directory
            assert work and folder
            path = folder / work.name / "primary.bin"
            before = await asyncio.to_thread(path.read_bytes)

            def fingerprints() -> dict[Path, bytes]:
                return {
                    p: sha256(p.read_bytes()).digest()
                    for p in (data_root / "queue.db", data_root / "settings.json", path, third_file)
                }

            third_file = third.result.path
            # DONE schedules an asynchronous queue write. Start the comparison
            # only once that transaction has committed, with no arbitrary sleep.
            archive = app.session.archive
            assert archive and archive.tail
            committed = archive.tail
            await committed
            assert not archive.error and archive.last and str(third.id) not in archive.last
            saved = await asyncio.to_thread(fingerprints)
            await pilot.press("escape", "down", "enter")
            history = app.screen.query_one(HistoryPanel)
            await until(lambda: history.page.total == 1)
            await pilot.press("c", "down", "enter")
            await until(lambda: history.page.total == 0)
            assert archive.tail is committed and not archive.error
            assert saved == await asyncio.to_thread(fingerprints)
            assert first.view == View.PAUSED and second in app.session.active
            await pilot.press("escape", "up", "enter", "home")
            await pilot.press("down", "x", "down", "enter")
            await until(lambda: second.finished)
            assert before == await asyncio.to_thread(path.read_bytes)
            assert app.screen.query_one(QueuePanel).current is second
            await pilot.press("home", "x", "down", "enter")
            assert first.finished

    asyncio.run(run())


def test_audio_remux(origin: Origin, configured: Settings, tmp_path: Path) -> None:
    gate = origin.gates["/audio.mp4"] = threading.Event()

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("down", "enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = origin.url + "audio.mp4"
            await pilot.press("enter")

            async def until(check: Callable[[], bool]) -> None:
                async with asyncio.timeout(22):
                    while not check():
                        assert not panel.failure
                        await pilot.pause(0.05)

            await until(lambda: panel.view == View.AUDIO)
            await pilot.press("end", "enter")
            await until(lambda: panel.update.resumable)
            await pilot.press("p")
            await until(lambda: panel.view == View.PAUSED)
            gate.set()
            await pilot.press("p")
            await until(lambda: panel.view == View.DONE)

    asyncio.run(run())
    assert [r[2] for r in origin.requests if r[1] == "stream"] == ["bytes=0-", "bytes=8192-"]
    original = tmp_path / "input.mp4"
    original.write_bytes(origin.data)
    folder = configured.download_directory
    assert folder
    (result,) = folder.iterdir()
    assert result.suffix == ".m4a"

    def packets(path: Path) -> bytes:
        return subprocess.check_output(
            [
                directory() / "ffprobe.exe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_packets",
                "-show_data_hash",
                "sha256",
                "-show_entries",
                "packet=data_hash:stream=codec_name,sample_rate,channels",
                "-of",
                "csv=p=0",
                path,
            ],
            timeout=10,
        )

    report = packets(result)
    assert b"aac" in report and report.count(b"SHA256:") > 70 and report == packets(original)


@pytest.mark.parametrize("mode", ["unsupported", "changed", "complete"])
def test_decision_after_save(origin: Origin, configured: Settings, mode: str) -> None:
    gate = origin.gates["/clip.mp4"] = threading.Event()
    if mode == "unsupported":
        origin.mode = "200"

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = origin.url + "clip.mp4"
            await pilot.press("enter")
            async with asyncio.timeout(25):
                while panel.view != View.VIDEO:
                    assert not panel.failure
                    await pilot.pause(0.05)
                await pilot.press("enter")
                while not panel.update.downloaded:
                    assert not panel.failure
                    await pilot.pause(0.05)
            assert panel.item
            item = panel.item
            if mode == "unsupported":
                await pilot.press("p")
                assert (
                    not item.pause_key
                    and panel.message == "unsupported"
                    and not item.transfer.stop.is_set()
                )
            await pilot.press("escape", "escape", "q")
            q = app.screen.query_one(QueuePanel)
            assert not q.confirm
            if mode == "unsupported":
                assert app.t("resume.warn") in " ".join(q.render().plain.split())
            await pilot.press("down", "enter")
            assert app._exit_task
            await app._exit_task
            assert item.view == (View.RESTART if mode == "unsupported" else View.HELD)
            if mode == "complete":
                # Model a crash after a durable track receipt but before processing.
                work = item.transfer.stop.work
                folder = item.transfer.folder
                assert work and folder
                path = folder / work.name / "primary.bin"
                await asyncio.to_thread(path.write_bytes, origin.data)
                full = replace(work, points=(await asyncio.to_thread(receipt, path),))
                await asyncio.to_thread(item.transfer.stop.save, full)
        gate.set()
        origin.gates.clear()
        before = len(origin.requests)
        if mode == "changed":
            origin.mode = "changed"
        other = CvdApp()
        async with other.run_test(size=(80, 24)) as pilot:
            assert len(origin.requests) == before
            current = other.session.items[item.id]
            await pilot.press("down", "down", "down", "enter")
            await pilot.press("down", "enter")
            async with asyncio.timeout(25):
                while current.view not in (View.RESTART, View.DONE):
                    assert not current.failure
                    await pilot.pause(0.05)
            if mode == "complete":
                assert current.result and len(origin.requests) == before
                return
            assert len(origin.requests) == before + int(mode == "changed")
            await pilot.press("enter", "enter")
            assert current.view == View.RESTART and not other.session.active
            assert len(origin.requests) == before + int(mode == "changed")
            origin.mode = "ok"
            await pilot.press("enter", "down", "enter")
            async with asyncio.timeout(25):
                while not current.finished:
                    await pilot.pause(0.05)
            assert current.result and current.id == item.id
            assert current.result.path.suffix == ".mp4"
            assert await asyncio.to_thread(current.result.path.read_bytes) == origin.data

    asyncio.run(run())


@pytest.mark.parametrize("interrupt", [False, True])
def test_local_conversion_and_download(
    origin: Origin,
    configured: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupt: bool,
) -> None:
    from cvd.media.models import Stage
    from cvd.tui.converter import ConversionPanel, Step

    path = tmp_path / "Parallel.mp4"
    subprocess.run(
        [
            directory() / "ffmpeg.exe",
            "-v",
            "error",
            "-nostdin",
            "-n",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=1280x720:r=30:d=12",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            path,
        ],
        timeout=30,
        check=True,
    )
    monkeypatch.setattr("cvd.folders.choose_file", lambda *_: str(path))
    gate = origin.gates["/parallel.mp4"] = threading.Event()

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(100, 32)) as pilot:

            async def until(check: Callable[[], bool]) -> None:
                async with asyncio.timeout(25):
                    while not check():
                        await pilot.pause(0.04)

            await pilot.press("enter")
            download = app.screen.query_one(DownloadPanel)
            download.editor.value = origin.url + "parallel.mp4"
            await pilot.press("enter")
            await until(lambda: download.view == View.VIDEO)
            await pilot.press("enter")
            await until(lambda: download.update.resumable)
            assert download.item
            item = download.item
            await pilot.press(
                "escape", "escape", "home", "down", "down", "enter", "down", "down", "down", "enter"
            )
            panel = app.screen.query_one(ConversionPanel)
            await until(lambda: panel.step == Step.OPTIONS)
            await pilot.press("enter", "enter")
            await until(lambda: panel.tick.stage == Stage.ENCODE and panel.tick.seconds > 0)
            assert app.animation.busy and item in app.session.active and app.local_job
            assert app.local_job.id != item.id and len(app.session.items) == 1
            if interrupt:
                await pilot.press("ctrl+c")
                assert app._exit_task
                await app._exit_task
                assert app.return_code == 130
            else:
                await pilot.press("x")
                assert panel.step == Step.CANCEL and panel.index == 0
                await pilot.press("escape", "escape", "down", "enter")
                await until(lambda: panel.step == Step.CANCELLED)
                assert app.animation.busy and not app.local_job and item in app.session.active
                await pilot.press("escape", "escape", "q", "down", "enter")
                assert app._exit_task
                await app._exit_task
                assert app.return_code == 0
            assert panel.operation_task and panel.operation_task.done()
        gate.set()
        recovered = CvdApp()
        async with recovered.run_test() as pilot:
            assert list(recovered.session.items) == [item.id]
            assert recovered.session.items[item.id].view == View.HELD
            await pilot.press("down", "down", "down", "enter")
            await pilot.press("down", "enter")
            async with asyncio.timeout(20):
                while not recovered.session.items[item.id].finished:
                    await pilot.pause(0.04)
            assert recovered.session.items[item.id].result

    asyncio.run(run())
    assert configured.download_directory
    (saved,) = configured.download_directory.iterdir()
    assert saved.read_bytes() == origin.data and path.exists()


def test_converter_rejects_embedded_url(origin: Origin, tmp_path: Path) -> None:
    from cvd.media.conversion import analyze

    path = tmp_path / "local.mp4"
    for manifest in (
        "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n" + origin.url + "entry.ts\n#EXT-X-ENDLIST",
        "ffconcat version 1.0\nfile '" + origin.url + "video.mp4'",
    ):
        path.write_text(manifest, encoding="utf-8")
        with pytest.raises(DownloadError, match=Reason.INVALID):
            analyze(str(path), threading.Event())
    assert not origin.requests


def test_unified_history(
    origin: Origin, configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cvd.tui.converter import ConversionPanel, Step

    folder = configured.download_directory
    assert folder
    gate = origin.gates["/film.mp4"] = threading.Event()
    origin.finish_after_gate = True
    db = History(data_root / "history.db")

    def cli(*args: str) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "cvd", *args, origin.url + "music.mp4?token=private08"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=30,
        )
        assert result.returncode == 0 and b"private08" not in result.stdout

    cli("--list")
    assert not db.path.exists()

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(110, 34)) as pilot:

            async def until(check: Callable[[], bool]) -> None:
                async with asyncio.timeout(22):
                    while not check():
                        await pilot.pause(0.05)

            await pilot.press("enter")
            download = app.screen.query_one(DownloadPanel)
            download.editor.value = origin.url + "film.mp4?token=private08"
            await pilot.press("enter")
            await until(lambda: download.view == View.VIDEO)
            await pilot.press("enter")
            await until(lambda: download.update.resumable)
            await pilot.press("escape", "escape", "down", "enter")
            history = app.screen.query_one(HistoryPanel)
            assert app.animation.busy and not history.current
            audio = asyncio.create_task(asyncio.to_thread(cli, "-a", "-q", "192"))
            gate.set()
            await until(lambda: history.current is not None)
            await audio
            await until(lambda: not app.animation.busy)
            await pilot.press("escape", "enter")
            await until(lambda: app.screen.query_one(HistoryPanel).page.total == 2)
            await pilot.press("escape", "home", "down", "down", "enter", "down", "down")
            monkeypatch.setattr("cvd.folders.choose_file", lambda *_: str(folder / "film.mp4"))
            await pilot.press("enter")
            converter = app.screen.query_one(ConversionPanel)
            await until(lambda: converter.step == Step.OPTIONS)
            await pilot.press("end", "enter", "enter")
            await until(lambda: converter.step == Step.DONE)
            await pilot.press("escape", "escape", "q")
        restart = CvdApp()
        async with restart.run_test() as pilot:
            await pilot.press("end", "up", "up", "up", "enter")
            panel = restart.screen.query_one(HistoryPanel)
            assert panel.pending
            await panel.pending
            assert panel.page.total == 3
            assert {row.kind for row in panel.page.rows} == {"video", "audio", "extract"}
            for row in panel.page.rows:
                detail = await asyncio.to_thread(details, row)
                assert detail.available and not detail.url
                assert detail.result.path == folder / row.name
                assert row.size == (await asyncio.to_thread(detail.result.path.stat)).st_size
                if row.kind == "audio":
                    assert row.facts.kbps == 192

    asyncio.run(run())
    assert len(list(folder.iterdir())) == 3
    saved = {p: sha256(p.read_bytes()).digest() for p in folder.iterdir()}
    db.remove(db.page("film.mp4").rows[0].uid)

    async def restart_after_delete() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            await pilot.press("end", "up", "up", "up", "enter")
            panel = app.screen.query_one(HistoryPanel)
            assert panel.pending
            await panel.pending
            assert panel.page.total == 2 and all(r.kind != "video" for r in panel.page.rows)

    asyncio.run(restart_after_delete())
    assert saved == {p: sha256(p.read_bytes()).digest() for p in folder.iterdir()}
    for path in data_root.rglob("*"):
        if path.is_file():
            assert (
                b"private08" not in path.read_bytes()
                and origin.url.encode() not in path.read_bytes()
            )


def test_cli_history_failure(
    origin: Origin, configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cvd.i18n import tr

    db = data_root / "history.db"
    db.write_bytes(b"damaged database")
    monkeypatch.setenv("PYTHONUTF8", "1")
    result = subprocess.run(
        [sys.executable, "-m", "cvd", "-q", "best", origin.url + "safe.mp4?token=private08"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert b"private08" not in result.stdout + result.stderr
    assert tr(configured.language, "history.write") in result.stderr.decode()
    assert db.read_bytes() == b"damaged database"
    assert configured.download_directory
    (saved,) = configured.download_directory.iterdir()
    reference = Path.cwd() / "reference.mp4"
    reference.write_bytes(origin.data)

    def packet_hashes(path: Path, stream: str) -> bytes:
        return subprocess.check_output(
            [
                directory() / "ffprobe.exe",
                "-v",
                "error",
                "-select_streams",
                stream,
                "-show_packets",
                "-show_data_hash",
                "sha256",
                "-show_entries",
                "packet=data_hash",
                "-of",
                "csv=p=0",
                path,
            ],
            timeout=10,
        )

    for stream in ("a:0", "v:0"):
        hashes = packet_hashes(saved, stream)
        assert b"SHA256:" in hashes and hashes == packet_hashes(reference, stream)


@pytest.mark.parametrize("mode", ["cut", "forbidden"])
def test_manual_retry(
    origin: Origin,
    configured: Settings,
    data_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    import multiprocessing

    from cvd import windows
    from cvd.media.models import Transport

    origin.mode = mode
    copied: list[str] = []
    monkeypatch.setattr(windows, "clipboard", copied.append)
    db = History(data_root / "history.db")

    def streams() -> list[str]:
        return [r[2] for r in origin.requests if r[1] == "stream"]

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.press("down", "enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = origin.url + "private-file.mp4?token=private09"
            await pilot.press("enter")

            async def until(view: View) -> None:
                async with asyncio.timeout(22):
                    while panel.view != view:
                        await pilot.pause(0.05)

            await until(View.AUDIO)
            await pilot.press("down", "enter")
            await until(View.FAILED)
            assert panel.failure and panel.failure.detail and panel.transfer
            detail = panel.failure.detail
            assert detail.stage == Stage.AUDIO and detail.transport == Transport.RANGE
            if mode == "cut":
                assert (
                    detail.reason == Reason.INCOMPLETE
                    and detail.downloaded
                    and detail.downloaded >= 8192
                )
            else:
                assert detail.reason == Reason.FORBIDDEN and detail.status == 403
            attempt = panel.transfer.attempt
            assert not db.path.exists()
            await pilot.press("down", "down", "enter")
            assert len(copied) == 1 and "stage=audio" in copied[0] and "mode=audio" in copied[0]
            assert "yt-dlp " in copied[0] and "transport=range" in copied[0]
            for secret in ("private09", "private-file", "http://", "Traceback", "Cookie"):
                assert secret not in copied[0] + panel.body.render().plain
            assert streams() == ["bytes=0-"] + (["bytes=16384-"] * 3 if mode == "cut" else [])
            assert not any(c.name == "cvd-media" for c in multiprocessing.active_children())
            probes = len(origin.requests)
            origin.mode = "ok"
            await pilot.press("home", "enter", "enter")
            await until(View.DONE)
            assert panel.transfer.attempt != attempt
            assert len(origin.requests) > probes + 1
            assert not any(c.name == "cvd-media" for c in multiprocessing.active_children())

    asyncio.run(run())
    assert streams() == ["bytes=0-"] + (["bytes=16384-"] * 4 if mode == "cut" else ["bytes=0-"])
    assert configured.download_directory
    (saved,) = configured.download_directory.iterdir()
    (entry,) = db.page().rows
    assert saved.suffix == ".mp3" and details(entry).result.path == saved
    assert (
        entry.facts.kbps == 256
        and ffmpeg.tracks(ffmpeg.probe(saved))["audio"]["codec_name"] == "mp3"
    )
    assert all(b"private09" not in p.read_bytes() for p in data_root.rglob("*") if p.is_file())


def test_cli_rate_limit(
    origin: Origin, configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin.mode = "rate"
    monkeypatch.setenv("PYTHONUTF8", "1")
    proc = subprocess.run(
        [sys.executable, "-m", "cvd", "--list", origin.url + "private-file.mp4?token=private09"],
        capture_output=True,
        timeout=25,
    )
    output = (proc.stdout + proc.stderr).decode()
    assert proc.returncode == 1 and "37" in output and "Получение информации" in output, output
    assert not (data_root / "history.db").exists() and len(origin.requests) == 1
    assert all(
        v not in output for v in ("private09", "http://", "Cookie", "Traceback", "private-file")
    )


def test_remote_probe_error(origin: Origin) -> None:
    origin.mode = "probe-error"
    with pytest.raises(DownloadError) as error:
        ffmpeg.probe(origin.url + "private-file.mp4?token=private09")
    assert (
        error.value.reason == Reason.NOT_FOUND
        and error.value.detail
        and error.value.detail.status == 404
    )
    assert "private09" not in str(error.value)


def test_publication_lock_and_restart(
    origin: Origin, configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cvd.media import engine, files

    folder = configured.download_directory
    assert folder

    def locked(
        source: Path, target: Path, copy: bool, *, before: Callable[[Path], None] | None = None
    ) -> Path:
        # Windows denies rename while the source is open without delete sharing.
        with source.open("rb"):
            return files.publish(source, target, copy, before=before)

    async def run() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            await pilot.press("enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = origin.url + "clip.mp4"
            with monkeypatch.context() as patch:
                patch.setattr(engine, "publish", locked)
                async with asyncio.timeout(30):
                    await pilot.press("enter")
                    while panel.view != View.VIDEO:
                        assert not panel.failure
                        await pilot.pause(0.05)
                    await pilot.press("enter")
                    while str(panel.view) != View.FAILED:
                        await pilot.pause(0.05)
            assert panel.failure and panel.failure.reason == Reason.PERMISSION
            assert panel.failure.detail and panel.failure.detail.stage == Stage.PUBLISH
            assert panel.failure.detail.code in (5, 32)
            path = panel.failure.recovery
            assert path and await asyncio.to_thread(path.read_bytes) == origin.data
            assert panel.item
            uid = panel.item.id
        count = len(origin.requests)
        other = CvdApp()
        async with other.run_test() as pilot:
            item = other.session.items[uid]
            assert item.view == View.COPY and item.ready and item.ready.path == path
            await pilot.press("down", "down", "down", "enter")
            await pilot.press("enter", "enter")
            current = other.screen.query_one(DownloadPanel)
            assert current.view == View.COPY and current.selected == 0
            await pilot.press("down", "enter")
            async with asyncio.timeout(8):
                while not item.finished:
                    await pilot.pause(0.05)
            assert (
                item.result and await asyncio.to_thread(item.result.path.read_bytes) == origin.data
            )
        last = CvdApp()
        async with last.run_test():
            assert not last.session.items and len(origin.requests) == count

    asyncio.run(run())
    (output,) = folder.iterdir()
    assert output.read_bytes() == origin.data and "(1)" not in output.name
    assert History(data_root / "history.db").page().total == 1


def test_resume_discards_only_uncommitted_tail(origin: Origin, tmp_path: Path) -> None:
    path = tmp_path / "part"
    path.write_bytes(origin.data[:8192])
    url = origin.url + "stable.mp4"
    point = replace(
        receipt(path),
        complete=False,
        total=len(origin.data),
        etag='"stable"',
        endpoint=sha256(url.encode()).hexdigest(),
    )
    with path.open("ab") as stream:
        stream.write(b"uncommitted data")
    module = importlib.import_module("yt_dlp")
    with module.YoutubeDL({"proxy": "", "quiet": True, "cachedir": False, "retries": 0}) as session:
        transfer_http(session, {"url": url}, Stage.VIDEO, path, point, lambda _: None)
    assert len(origin.requests) == 1 and origin.requests[0][2] == "bytes=8192-"
    assert path.read_bytes() == origin.data


@pytest.mark.parametrize("changed", [True, False])
def test_new_dns_requires_matching_range(origin: Origin, tmp_path: Path, changed: bool) -> None:
    import hashlib

    from cvd.network import DNS, Network

    old = Network()
    current = Network(dns=DNS.CLOUDFLARE)
    path = tmp_path / "primary.bin"
    prefix = origin.data[:8192]
    path.write_bytes(prefix)
    url = origin.url + "clip.mp4"
    point = replace(
        receipt(path),
        complete=False,
        total=len(origin.data),
        etag='"stable"',
        endpoint=hashlib.sha256(url.encode()).hexdigest(),
    )
    if changed:
        origin.mode = "changed"
    with importlib.import_module("yt_dlp").YoutubeDL(
        {"proxy": "", "quiet": True, "cachedir": False, "retries": 0}
    ) as session:

        def resume() -> None:
            transfer_http(
                session,
                {"url": url},
                Stage.VIDEO,
                path,
                point,
                lambda _: None,
                same_route=old.fingerprint == current.fingerprint,
            )

        if changed:
            with pytest.raises(DownloadError) as error:
                resume()
            assert error.value.reason == Reason.RESUME and path.read_bytes() == prefix
        else:
            resume()
            assert path.read_bytes() == origin.data
    assert len(origin.requests) == 1 and origin.requests[0][2:4] == ("bytes=8192-", "")


def test_reset_and_neighbour(origin: Origin, configured: Settings, data_root: Path) -> None:
    origin.data += struct.pack(">I", 6 * 1024**2 + 8) + b"free" + bytes(6 * 1024**2)
    origin.mode = "reset"

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(110, 35)) as pilot:

            async def until(check: Callable[[], bool]) -> None:
                async with asyncio.timeout(25):
                    while not check():
                        await pilot.pause(0.05)

            for name in ("broken", "neighbour"):
                await pilot.press("home", "enter")
                panel = app.screen.query_one(DownloadPanel)
                panel.editor.value = origin.url + name + ".mp4"
                await pilot.press("enter")
                await until(lambda: app.screen.query_one(DownloadPanel).view == View.VIDEO)
                await pilot.press("enter")
                await until(
                    lambda: app.screen.query_one(DownloadPanel).view in (View.FAILED, View.DONE)
                )
                if name == "broken":
                    assert panel.item and panel.failure and panel.failure.detail
                    print("reset", panel.failure.detail)
                    if sys.platform == "win32":
                        assert panel.failure.detail.code == 10054
                    assert panel.failure.reason in (Reason.RESET, Reason.INCOMPLETE, Reason.NETWORK)
                    assert panel.item.saved_range == 4 * 1024**2
                    assert not app.session.active
                    origin.mode = "ok"
                else:
                    assert panel.result
                await pilot.press("escape")
            first, neighbour = app.session.items.values()
            assert neighbour.result and neighbour.result.path.read_bytes() == origin.data
            stamp = neighbour.result.path.stat().st_mtime_ns
            assert first.view == View.FAILED
            app.open_item(first)
            await pilot.pause()
            await pilot.press("r")
            await until(lambda: first.view == View.DONE)
            assert first.result and first.result.path.read_bytes() == origin.data
            assert neighbour.result.path.stat().st_mtime_ns == stamp

    asyncio.run(run())
    assert [(r[0], r[2], r[3]) for r in origin.requests if r[1] == "stream"] == [
        ("/broken.mp4", "bytes=0-", ""),
        *[("/broken.mp4", "bytes=4194304-", '"stable"')] * 3,
        ("/neighbour.mp4", "bytes=0-", ""),
        ("/broken.mp4", "bytes=4194304-", '"stable"'),
    ]
    assert History(data_root / "history.db").page().total == 2
    assert configured.download_directory and len(list(configured.download_directory.iterdir())) == 2


@pytest.mark.parametrize(
    ("blocks", "etag", "offset"), [(0, '"ok"', 0), (2, '"ok"', 16384), (2, 'W/"weak"', 0)]
)
def test_timeout_checkpoint(tmp_path: Path, blocks: int, etag: str, offset: int) -> None:
    from cvd.media.models import Update

    class Response:
        status = 206
        url = "https://example.test/a"

        def __init__(self) -> None:
            self.headers = {
                "ETag": etag,
                "Content-Range": "bytes 0-32767/32768",
                "Content-Length": "32768",
            }

        closed = False
        reads = 0

        def read(self, n: int) -> bytes:
            if self.reads == blocks:
                raise TimeoutError
            self.reads += 1
            return b"x" * n

        def close(self) -> None:
            self.closed = True

        def urlopen(self, request: object) -> "Response":
            return self

    source = Response()
    updates: list[Update] = []
    path = tmp_path / "primary.bin"
    with pytest.raises(TimeoutError):
        transfer_http(source, {"url": source.url}, Stage.VIDEO, path, None, updates.append)
    assert source.closed and path.stat().st_size == blocks * 8192
    latest = [u for u in updates if u.point][-1]
    assert latest.point and latest.point.offset == offset
    assert latest.resumable == bool(offset)
    assert latest.point.digest == sha256(path.read_bytes()[:offset]).hexdigest()

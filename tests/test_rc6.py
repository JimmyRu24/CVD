"""RC6 acceptance at HTTP, workspace and media boundaries. Loopback only."""

import importlib
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from cvd import folders
from cvd.download_cli import Console
from cvd.media import engine, ffmpeg, http_stream
from cvd.media.binaries import directory
from cvd.media.checkpoint import Control, Work, receipt
from cvd.media.conversion_plan import Operation, arguments, recipes, verify
from cvd.media.local import Source as FileSource
from cvd.media.local import inspect
from cvd.media.models import (
    DownloadError,
    Failure,
    Media,
    Plan,
    Quality,
    Reason,
    Request,
    Stage,
    Stream,
    Update,
)
from cvd.media.process import transfer
from cvd.media.source import Source, options
from cvd.settings import Language

VIDEO = Stream(0, "137", "mp4", "avc1", "", 320, 180, 25)
AUDIO = Stream(1, "140", "m4a", "", "aac")
MEDIA = Media("clip", "Movie", None, "Example", 3, (VIDEO,))
PLAN = Plan(Quality(VIDEO), "mp4")
BODY = bytes(range(256)) * 6000
OFFSET = 1200000


class Wire:
    def __init__(self) -> None:
        self.url = ""
        self.requests: list[tuple[str, str]] = []
        self.data = BODY
        self.cuts = 0
        self.status = 206
        self.etag = '"stable"'
        self.modified = "Wed, 01 Jan 2025 00:00:00 GMT"


@pytest.fixture
def wire() -> Iterator[Wire]:
    w = Wire()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            header = self.headers.get("Range", "")
            w.requests.append((header, self.headers.get("If-Range", "")))
            if w.status >= 400:
                self.send_error(w.status)
                return
            a, _, b = header.removeprefix("bytes=").partition("-")
            n = len(w.data)
            start = int(a or 0)
            end = int(b) + 1 if b else n
            self.send_response(206 if header else 200)
            if header:
                self.send_header("Content-Range", f"bytes {start}-{end - 1}/{n}")
            if w.etag:
                self.send_header("ETag", w.etag)
            self.send_header("Last-Modified", w.modified)
            self.send_header("Content-Length", str(end - start))
            self.end_headers()
            if w.cuts:
                end = min(end, start + 16384)
                w.cuts -= 1
            self.wfile.write(w.data[start:end])

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        w.url = f"http://127.0.0.1:{server.server_port}/track"
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield w
        finally:
            server.shutdown()
            thread.join(2)


def download(wire: Wire, root: Path, control: Control | None, check: Any = None) -> None:
    adapter = Source(control.record if control else lambda _: None)
    if check:
        adapter.check = check
    adapter.raw = {
        "id": "clip",
        "extractor_key": "Example",
        "title": "Movie",
        "formats": [{"url": wire.url + "?token=fresh", "protocol": "http", "format_id": "137"}],
    }
    with importlib.import_module("yt_dlp").YoutubeDL(options(adapter.progress, False)) as session:
        adapter.session = session
        adapter.download(
            VIDEO, Stage.VIDEO, root / "primary.bin", control.work if control else None
        )


@pytest.mark.parametrize(
    "fault", ["none", "tail", "etag", "weak", "absent", "size", "modified", "source"]
)
def test_refresh(wire: Wire, tmp_path: Path, fault: str) -> None:
    c = Control()
    root = c.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False).parent
    part = root / "primary.bin"
    part.write_bytes(BODY[:OFFSET])
    point = replace(
        receipt(part),
        total=len(BODY),
        complete=False,
        etag=wire.etag,
        modified=wire.modified,
        endpoint=sha256((wire.url + "?token=old").encode()).hexdigest(),
    )
    c.record(Update(Stage.VIDEO, point=point))
    c.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False)
    if fault == "none":
        download(wire, root, c)
        assert part.read_bytes() == BODY
        assert any(r.startswith(f"bytes={OFFSET - 2**20}-") for r, _ in wire.requests)
        assert not wire.requests[0][1]
    else:
        if fault == "tail":
            wire.data = BODY[: OFFSET - 1] + b"!" + BODY[OFFSET:]
        if fault == "etag":
            wire.etag = '"other"'
        if fault == "weak":
            wire.etag = 'W/"stable"'
        if fault == "absent":
            wire.etag = ""
        if fault == "modified":
            wire.modified = "Thu, 02 Jan 2025 00:00:00 GMT"
        if fault == "source":
            assert c.work
            c.work = replace(c.work, media=replace(MEDIA, source="other"))
        if fault == "size":
            wire.data += b"!"
        with pytest.raises(DownloadError, match=Reason.RESUME.value):
            download(wire, root, c)
        assert part.read_bytes() == BODY[:OFFSET]
        assert c.work and c.work.points == (point,)


@pytest.mark.parametrize("queue", [True, False])
def test_direct_retry(wire: Wire, tmp_path: Path, queue: bool) -> None:
    wire.cuts = 1
    control = Control() if queue else None
    root = (
        control.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False).parent
        if control
        else tmp_path
    )
    download(wire, root, control)
    assert (root / "primary.bin").read_bytes() == BODY
    assert len(wire.requests) == 2 and wire.requests[1] == ("bytes=16384-", wire.etag)


def test_discard_owned_processing_output(tmp_path: Path, wire: Wire) -> None:
    control = Control()
    media = replace(MEDIA, direct=True)
    output = control.prepare(tmp_path, media, PLAN, tmp_path / "clip.mp4", False)
    other = output.with_name("ready-" + "a" * 32 + ".mp4")
    other.write_bytes(b"untouched")
    adapter = Source(control.record)
    adapter.raw = {"formats": [{"url": wire.url, "protocol": "http"}]}
    with importlib.import_module("yt_dlp").YoutubeDL(options(adapter.progress, False)) as session:
        adapter.session = session
        with pytest.raises(DownloadError, match=Reason.INVALID.value):
            transfer(adapter, PLAN, output, control.record, control.work)
    assert control.work and control.work.complete
    control.work.cleanup(tmp_path)
    assert not output.exists()
    assert other.read_bytes() == b"untouched"


def test_folder_link(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    if sys.platform == "win32":
        importlib.import_module("_winapi").CreateJunction(str(real), str(link))
    else:
        link.symlink_to(real, target_is_directory=True)
    for path in (link, link / "child"):
        with pytest.raises(OSError):
            folders.check_directory(path, create=True)
    assert not list(real.iterdir())


def test_cli_saves_complete_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tmp_path = tmp_path / "downloads"
    tmp_path.mkdir()

    class Pipe:
        def __init__(self) -> None:
            self.responses: list[object] = [replace(MEDIA, streams=(VIDEO, AUDIO))]

        def send(self, value: object) -> None:
            if isinstance(value, tuple):
                plan, output = value
                assert plan.quality.sound
                primary = output.parent / "primary.bin"
                primary.write_bytes(BODY)
                (output.parent / "sound.bin").write_bytes(b"short")
                self.responses.extend(
                    [
                        Update(Stage.VIDEO, point=receipt(primary)),
                        Failure(Reason.INCOMPLETE, stage=Stage.AUDIO),
                    ]
                )

        def poll(self, timeout: float) -> bool:
            return True

        def recv(self) -> object:
            return self.responses.pop(0)

    @contextmanager
    def worker() -> Iterator[Pipe]:
        yield Pipe()

    monkeypatch.setattr(engine, "worker", worker)
    console = Console(Language.RU, False)
    request = Request("http://127.0.0.1/movie", quality="best")
    for attempt in (1, 2):
        with pytest.raises(DownloadError) as err:
            engine.run(request, tmp_path, console, lambda _: None)
        console.error(request, err.value)
        saved = list(tmp_path.iterdir())
        assert len(saved) == attempt and all(p.is_file() and p.read_bytes() == BODY for p in saved)
        captured = capsys.readouterr().err
        assert any(str(f) in captured for f in saved)


def test_edit_list_remux(tmp_path: Path) -> None:
    original = tmp_path / "long.mp4"
    trimmed = tmp_path / "cut.mp4"
    output = tmp_path / "cut.mkv"

    def ff(*args: object) -> None:
        subprocess.run(
            [str(directory() / "ffmpeg.exe"), "-nostdin", "-v", "error", "-n", *map(str, args)],
            check=True,
            timeout=30,
        )

    ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=6", "-g", 125, "-c:v", "libx264", original)
    ff("-ss", 1.4, "-i", original, "-t", 3, "-c", "copy", trimmed)
    before = receipt(trimmed)
    clip = inspect(trimmed)
    source = FileSource(clip, frozenset({"libx264"}), frozenset({"matroska"}))
    r = next(r for r in recipes(source, Operation.VIDEO_FORMAT) if r.ext == "mkv")
    subprocess.run(arguments(r, output), capture_output=True, check=True, timeout=30)
    verify(r, inspect(output))
    assert abs(inspect(output).duration - clip.duration) < 0.25
    assert receipt(trimmed) == before


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 process I/O counters")
@pytest.mark.parametrize("moving", [True, False])
def test_faststart_gap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moving: bool) -> None:
    import time

    from cvd.media.models import Processing

    monkeypatch.setattr(ffmpeg, "MOVE_POLL", 0.10, raising=False)
    sample = tmp_path / "test.mp4"
    program = """
import sys,time
with open(sys.argv[-1],'wb',buffering=0) as f:
    f.write(bytes(65536))
    print('[mp4 @ test] Starting second pass: moving the moov atom',flush=True)
    for i in range(18):
        time.sleep(0.06)
        if sys.argv[1]=='move':
            f.seek(0)
            f.write(bytes(65536))
    print('progress=end',flush=True)
"""
    events: list[tuple[float, Processing]] = []

    def report(event: Processing) -> None:
        events.append((time.monotonic(), event))

    ffmpeg.run_progress(
        [
            sys.executable,
            "-c",
            program,
            "move" if moving else "stuck",
            "-movflags",
            "+faststart",
            str(sample),
        ],
        report,
        Reason.MERGE,
        "remux",
        None,
    )
    before_end = [t for t, data in events[:-1]]
    if moving:
        assert len(before_end) >= 3 and events[-1][0] - before_end[-1] < 0.5
    else:
        assert len(before_end) <= 1


@pytest.mark.parametrize("status", [403, 404, 503])
def test_direct_no_retry_on_status(wire: Wire, tmp_path: Path, status: int) -> None:
    wire.status = status
    with pytest.raises(DownloadError) as err:
        download(wire, tmp_path, None)
    assert err.value.detail and err.value.detail.status == status
    assert len(wire.requests) == 1


def test_one_budget_and_timeout(
    wire: Wire, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(http_stream, "DELAYS", (0.01, 0.02, 0.04))
    wire.cuts = 5
    with importlib.import_module("yt_dlp").YoutubeDL(options(lambda _: None, False)) as session:
        calls = []
        real = session.urlopen

        def fetch(req: Any) -> Any:
            calls.append(req.extensions["timeout"])
            if len(calls) == 1:
                raise TimeoutError
            return real(req)

        session.urlopen = fetch
        path = tmp_path / "primary.bin"
        with pytest.raises(Exception) as err:
            http_stream.transfer_http(
                session, {"url": wire.url}, Stage.VIDEO, path, None, lambda _: None, retries=3
            )
        assert http_stream._interrupted(err.value)
        assert calls == [30] * 4
        assert wire.requests == [
            ("bytes=0-", ""),
            ("bytes=16384-", wire.etag),
            ("bytes=32768-", wire.etag),
        ]
        assert path.read_bytes() == BODY[:49152]


@pytest.mark.parametrize("pause", [True, False])
def test_stop_in_backoff(wire: Wire, tmp_path: Path, pause: bool) -> None:
    c = Control()
    wire.cuts = 2
    root = c.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False).parent
    waiting = threading.Event()

    def send(update: Update) -> None:
        c.record(update)
        if update.downloaded == 16384 and update.point is None and not update.speed:
            waiting.set()

    def check() -> None:
        if waiting.is_set():
            c.pausing = pause
            c.set()
            raise DownloadError(Reason.CANCELLED)

    path = root / "primary.bin"
    with (
        importlib.import_module("yt_dlp").YoutubeDL(options(lambda _: None, False)) as session,
        pytest.raises(DownloadError, match=Reason.CANCELLED.value),
    ):
        http_stream.transfer_http(
            session, {"url": wire.url}, Stage.VIDEO, path, None, send, retries=3, check=check
        )
    assert len(wire.requests) == 1
    assert c.work and c.work.points[0].offset == 16384
    assert path.read_bytes() == BODY[:16384]


@pytest.mark.parametrize(
    "change", ["identifier", "source", "duration", "track", "container", "size"]
)
def test_resume_requires_same_selection(tmp_path: Path, change: str) -> None:
    from cvd.media.models import Size

    c = Control()
    target = tmp_path / "out.mp4"
    root = c.prepare(tmp_path, MEDIA, PLAN, target, False).parent
    part = root / "primary.bin"
    part.write_bytes(BODY[:OFFSET])
    point = replace(receipt(part), total=len(BODY), complete=False, etag='"tag"')
    c.record(Update(Stage.VIDEO, point=point))
    media = MEDIA
    track = VIDEO
    if change == "identifier":
        media = replace(media, identifier="other")
    if change == "source":
        media = replace(media, source="other")
    if change == "duration":
        media = replace(media, duration=4)
    if change == "track":
        track = replace(track, format_id="other")
    if change == "container":
        track = replace(track, container="webm")
    if change == "size":
        track = replace(track, size=Size(len(BODY) + 1))
    with pytest.raises(DownloadError, match=Reason.RESUME.value):
        c.prepare(tmp_path, media, replace(PLAN, quality=Quality(track)), target, False)
    assert part.read_bytes() == BODY[:OFFSET]


@pytest.mark.parametrize("scenario", ["failed", "replaced", "verified", "root", "hardlink"])
def test_cleanup_after_restart(tmp_path: Path, scenario: str) -> None:
    c = Control()
    output = c.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False)
    output.write_bytes(b"draft")
    stamp = receipt(output)
    c.record(Update(Stage.MERGE, draft=replace(stamp, complete=False)))
    assert c.work
    work = Work.load(asdict(c.work))
    assert work.draft
    if scenario == "verified":
        work = replace(work, ready=stamp, draft=None)
    if scenario == "replaced":
        output.rename(output.with_suffix(".old"))
    if scenario == "root":
        output.parent.rename(tmp_path / "original")
        output.parent.mkdir()
    if scenario in ("replaced", "root"):
        output.write_bytes(b"foreign")
    if scenario == "hardlink":
        (tmp_path / "alias").hardlink_to(output)
    work.cleanup(tmp_path)
    if scenario == "failed":
        assert not output.exists()
    else:
        assert output.read_bytes() == (b"foreign" if scenario in ("replaced", "root") else b"draft")

"""Direct streams, including origins that cap open-ended byte ranges."""

import importlib
import threading
from collections.abc import Iterator
from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from cvd.media.checkpoint import Control
from cvd.media.http_stream import transfer_http
from cvd.media.models import DownloadError, Media, Plan, Quality, Reason, Stage, Stream, Update
from cvd.media.source import Source, options
from cvd.settings import Settings

BODY = bytes(range(256)) * 32
VIDEO = Stream(0, "137", "mp4", "avc1", "", 1280, 720, 25)
AUDIO = Stream(1, "140", "m4a", "", "aac")
MEDIA = Media("stable-id", "Title", None, "Youtube", 9.0, (VIDEO, AUDIO))
PLAN = Plan(Quality(VIDEO, AUDIO), "mp4")


@pytest.fixture
def capped() -> Iterator[tuple[str, list[tuple[str, str]]]]:
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            header = self.headers.get("Range", "")
            calls.append((header, self.headers.get("If-Range", "")))
            start = int(header[6:].split("-")[0]) if header else 0
            end = min(start + 4096, len(BODY)) if header else len(BODY)
            self.send_response(206 if header else 200)
            if header:
                self.send_header("Content-Range", f"bytes {start}-{end - 1}/{len(BODY)}")
            self.send_header("Content-Length", str(end - start))
            self.send_header("ETag", '"stable"')
            self.end_headers()
            self.wfile.write(BODY[start:end])

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/video.mp4", calls
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_capped_first_response_and_native(
    capped: tuple[str, list[tuple[str, str]]], tmp_path: Path
) -> None:
    url, calls = capped
    yt = importlib.import_module("yt_dlp")
    updates: list[Update] = []
    adapter = Source(updates.append)
    adapter.raw = {
        "id": "stable-id",
        "title": "Title",
        "formats": [{"url": url, "protocol": "http", "ext": "mp4", "format_id": "137"}],
    }
    with yt.YoutubeDL(options(adapter.progress, False)) as session:
        adapter.session = session
        plain = tmp_path / "native.bin"
        adapter.download(VIDEO, Stage.VIDEO, plain)
        assert plain.read_bytes() == BODY
        assert calls == [("", "")]
        calls.clear()
        control = Control()
        path = (
            control.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False).parent
            / "primary.bin"
        )
        adapter.download(VIDEO, Stage.VIDEO, path, control.work)
        assert calls == [("bytes=0-", ""), ("bytes=4096-", '"stable"')]
        assert path.read_bytes() == plain.read_bytes()
        point = updates[-1].point
        assert point and point.complete and point.digest == sha256(BODY).hexdigest()


class Reply:
    status = 206
    url = "https://example.test/a"

    def __init__(self, data: bytes, start: int = 0, tag: str = '"strong"') -> None:
        self.headers = {
            "Content-Length": str(len(data)),
            "ETag": tag,
            "Content-Range": f"bytes {start}-{start + len(data) - 1}/{len(BODY)}",
        }
        self.data = data
        self.closed = False

    def read(self, n: int) -> bytes:
        chunk, self.data = self.data[:n], self.data[n:]
        return chunk

    def close(self) -> None:
        self.closed = True


class Wire:
    def __init__(self, *responses: Reply) -> None:
        self.responses = list(responses)
        self.calls: list[str] = []

    def urlopen(self, request: Any) -> Reply:
        self.calls.append(request.headers["Range"])
        return self.responses.pop(0)


def broken_pair(folder: Path) -> Control:
    control = Control()
    root = control.prepare(folder, MEDIA, PLAN, folder / "out.mp4", False).parent
    fmt = {"url": Reply.url}
    transfer_http(Wire(Reply(BODY)), fmt, Stage.VIDEO, root / "primary.bin", None, control.record)
    sound = Reply(BODY, tag="")
    sound.data = BODY[:4096]
    with pytest.raises(DownloadError, match=Reason.INCOMPLETE.value):
        transfer_http(Wire(sound), fmt, Stage.AUDIO, root / "sound.bin", None, control.record)
    return control


def test_partial_audio_can_restart_independently(tmp_path: Path) -> None:
    control = broken_pair(tmp_path)
    work = control.work
    assert work and work.points[0].complete and not work.can_resume
    assert work.points[1].etag == ""
    root = work.root(tmp_path)
    with pytest.raises(DownloadError, match=Reason.RESUME.value):
        work.check(tmp_path)
    control.restart_sound = True
    control.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False)
    assert control.work and control.work.points == work.points[:1]
    assert (root / "primary.bin").read_bytes() == BODY
    assert not (root / "sound.bin").exists()
    wire = Wire(Reply(BODY))
    source = Source(control.record)
    source.session = wire
    source.raw = {"formats": [{}, {"url": Reply.url + "?updated=1", "protocol": "https"}]}
    source.download(VIDEO, Stage.VIDEO, root / "primary.bin", control.work)
    source.download(AUDIO, Stage.AUDIO, root / "sound.bin", control.work)
    assert wire.calls == ["bytes=0-"] and control.work.complete


def test_changed_plan_keeps_both_inputs(tmp_path: Path) -> None:
    control = broken_pair(tmp_path)
    assert control.work
    root = control.work.root(tmp_path)
    control.restart_sound = True
    with pytest.raises(DownloadError, match=Reason.RESUME.value):
        control.prepare(
            tmp_path, replace(MEDIA, identifier="other"), PLAN, tmp_path / "out.mp4", False
        )
    assert (root / "primary.bin").read_bytes() == BODY
    assert (root / "sound.bin").read_bytes() == BODY[:4096]


@pytest.mark.parametrize(
    "fault",
    [
        "start",
        "end",
        "length",
        "total",
        "invalid_length",
        "etag",
        "weak",
        "encoding",
        "endpoint",
        "ignored",
        "unsatisfied",
        "empty",
        "overflow",
        "missing_tag",
    ],
)
def test_subsequent_block_rejects_mismatch(tmp_path: Path, fault: str) -> None:
    first = Reply(BODY[:4096])
    last = Reply(BODY[4096:], 4096)
    if fault == "start":
        last.headers["Content-Range"] = "bytes 4095-8190/8192"
    elif fault == "end":
        last.headers["Content-Range"] = "bytes 4096-8192/8192"
    elif fault in ("length", "invalid_length"):
        last.headers["Content-Length"] = "4097" if fault == "length" else "+4096"
    elif fault == "total":
        last.headers["Content-Range"] = "bytes 4096-8191/8193"
    elif fault == "etag":
        last.headers["ETag"] = '"other"'
    elif fault == "weak":
        last.headers["ETag"] = 'W/"strong"'
    elif fault == "missing_tag":
        first.headers.pop("ETag")
    elif fault == "encoding":
        last.headers["Content-Encoding"] = "gzip"
    elif fault == "endpoint":
        last.url += "?signature=refreshed"
    elif fault == "ignored":
        last.status = 200
    elif fault == "unsatisfied":
        last.status = 416
    elif fault == "overflow":
        last.data += b"!"
    else:
        last.data = b""
    path = tmp_path / "primary.bin"
    wire = Wire(first, last)
    updates: list[Update] = []
    with pytest.raises(DownloadError) as error:
        transfer_http(wire, {"url": Reply.url}, Stage.VIDEO, path, None, updates.append)
    if fault == "missing_tag":
        assert error.value.reason == Reason.UNVERIFIED_RANGE
    else:
        assert error.value.reason in (Reason.RESUME, Reason.INCOMPLETE, Reason.STREAM)
    assert not any(u.point and u.point.complete for u in updates)
    assert first.closed
    if fault == "missing_tag":
        assert not path.exists() and len(wire.calls) == 1
    else:
        assert path.read_bytes() == BODY[:4096] and last.closed and len(wire.calls) == 2


def test_cancel_before_next_block_and_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cvd.media import http_stream

    for cancel in (True, False):
        wire = Wire(Reply(BODY[:4096]), Reply(BODY[4096:], 4096))
        path = tmp_path / str(cancel)

        def check(cancel: bool = cancel, path: Path = path) -> None:
            if cancel and path.exists() and path.stat().st_size == 4096:
                raise DownloadError(Reason.CANCELLED)

        if not cancel:
            monkeypatch.setattr(http_stream, "MAX_BLOCKS", 1)
        with pytest.raises(DownloadError) as caught:
            transfer_http(
                wire, {"url": Reply.url}, Stage.VIDEO, path, None, lambda _: None, check=check
            )
        assert caught.value.reason == (Reason.CANCELLED if cancel else Reason.INCOMPLETE)
        assert path.read_bytes() == BODY[:4096] and len(wire.calls) == 1


def test_changed_temporary_url_never_appends(tmp_path: Path) -> None:
    from cvd.media.checkpoint import receipt

    path = tmp_path / "primary.bin"
    path.write_bytes(BODY[:4096])
    point = replace(
        receipt(path),
        complete=False,
        total=len(BODY),
        etag='"strong"',
        endpoint=sha256(Reply.url.encode()).hexdigest(),
    )
    response = Reply(BODY[4096:], 4096)
    response.url += "?signed=changed"
    with pytest.raises(DownloadError, match=Reason.RESUME.value):
        transfer_http(
            Wire(response), {"url": response.url}, Stage.VIDEO, path, point, lambda _: None
        )
    assert path.read_bytes() == BODY[:4096]


def test_preflight_and_enospc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import errno
    from types import SimpleNamespace

    from cvd.media.diagnostics import classify
    from cvd.media.files import planned_space
    from cvd.media.models import Size

    p = replace(
        PLAN,
        quality=Quality(replace(VIDEO, size=Size(7000000)), replace(AUDIO, size=Size(1000000))),
    )
    assert planned_space(p, 9) > 16000000
    assert planned_space(p, 9, 7000000) == planned_space(p, 9) - 7000000
    path = tmp_path / "part"
    monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(DownloadError, match=Reason.SPACE.value):
        transfer_http(
            Wire(Reply(BODY)), {"url": Reply.url}, Stage.VIDEO, path, None, lambda _: None
        )
    assert not path.exists()
    monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=10**8))

    def full(fd: int) -> None:
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr("os.fsync", full)
    with pytest.raises(OSError) as exc:
        transfer_http(
            Wire(Reply(BODY)), {"url": Reply.url}, Stage.VIDEO, path, None, lambda _: None
        )
    assert classify(exc.value, Reason.STREAM).reason == Reason.SPACE


def test_end_and_duration_with_real_media(tmp_path: Path) -> None:
    import subprocess

    from cvd.media import ffmpeg
    from cvd.media.binaries import FFMPEG, directory, installed

    if not installed(FFMPEG):
        pytest.skip("Prepare FFmpeg first")
    out = tmp_path / "original.mp4"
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
            "testsrc2=size=1280x720:rate=25",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-movflags",
            "+faststart",
            out,
        ],
        check=True,
        timeout=25,
    )
    plan = Plan(Quality(VIDEO), "mp4")
    assert ffmpeg.verify(plan, out).width == 1280
    assert ffmpeg.verify(plan, out, 1.15).height == 720
    with pytest.raises(DownloadError, match=Reason.INVALID.value):
        ffmpeg.verify(plan, out, 9.0)
    body = out.read_bytes()
    cut = tmp_path / "short.mp4"
    cut.write_bytes(body[: len(body) * 3 // 4])
    with pytest.raises(DownloadError, match=Reason.INVALID.value):
        ffmpeg.verify(plan, cut)


def test_audio_restart_rejects_replaced_files(tmp_path: Path) -> None:
    control = broken_pair(tmp_path)
    assert control.work
    root = control.work.root(tmp_path)
    victim = root / "sound.bin"
    victim.rename(root / "old")
    victim.write_bytes(b"other")
    control.restart_sound = True
    with pytest.raises(DownloadError, match=Reason.RESUME.value):
        control.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False)
    assert victim.read_bytes() == b"other" and (root / "primary.bin").read_bytes() == BODY


def test_split_queue_confirm_after_reopening(
    configured: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from cvd.media import engine
    from cvd.media.models import Failure, Request
    from cvd.tui import CvdApp
    from cvd.tui.download import DownloadPanel
    from cvd.tui.session import Item
    from cvd.tui.transfer import Intent, Transfer, View

    folder = configured.download_directory
    assert folder
    saved = broken_pair(folder).work
    assert saved
    root = saved.root(folder)
    calls: list[bool] = []

    def run(
        request: Request, folder: Path, client: Transfer, progress: Any, stop: Control, **kw: Any
    ) -> None:
        calls.append(stop.restart_sound)
        stop.prepare(folder, MEDIA, PLAN, folder / "out.mp4", False)
        raise DownloadError(Reason.TIMEOUT)

    monkeypatch.setattr(engine, "run", run)

    async def trial() -> None:
        first = CvdApp()
        async with first.run_test():
            intent = Intent.from_plan(PLAN)
            transfer = Transfer(Request(Reply.url), folder, first.session.deliver, intent=intent)
            item = Item(transfer, View.FAILED, title="clip", intent=intent)
            detail = Failure(Reason.TIMEOUT, stage=Stage.AUDIO, offset=4096)
            item.failure = DownloadError(Reason.TIMEOUT, detail=detail)
            first.session.items[item.id] = item
            first.session.changed()
            store = first.session.archive
            assert store and await store.flush(first.session)
            await asyncio.to_thread(transfer.stop.save, saved)
        app = CvdApp()
        async with app.run_test(size=(110, 35)) as pilot:
            found = app.session.items[item.id]
            assert found.view == View.RESTART and found.saved_video
            assert found.failure and found.failure.detail == detail
            await pilot.press("down", "down", "down", "enter", "enter", "enter")
            panel = app.screen.query_one(DownloadPanel)
            assert panel.options() == ("keep_paused", "restart_sound", "restart", "details")
            await pilot.press("enter")
            assert not calls and (root / "sound.bin").read_bytes() == BODY[:4096]
            await pilot.press("enter", "down", "enter")
            async with asyncio.timeout(5):
                while found.operation:
                    await pilot.pause(0.05)
            assert calls == [True]
            assert (root / "primary.bin").read_bytes() == BODY and not (root / "sound.bin").exists()
            assert found.id == item.id and len(app.session.items) == 1

    asyncio.run(trial())


def test_split_tracks_actual_mux_and_recovery(tmp_path: Path) -> None:
    import subprocess
    from dataclasses import asdict

    from cvd.media import ffmpeg
    from cvd.media.binaries import FFMPEG, directory, installed
    from cvd.media.checkpoint import Work
    from cvd.media.process import transfer

    if not installed(FFMPEG):
        pytest.skip("Prepare FFmpeg first")
    clip = tmp_path / "test.mp4"
    track = tmp_path / "test.m4a"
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
            "testsrc2=size=1280x720:rate=25",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-map",
            "0:v",
            "-t",
            "9",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            clip,
            "-map",
            "1:a",
            "-t",
            "9",
            "-c:a",
            "aac",
            track,
        ],
        check=True,
        timeout=30,
    )

    def response(path: Path) -> Reply:
        body = path.read_bytes()
        reply = Reply(body, tag="")
        reply.headers["Content-Range"] = f"bytes 0-{len(body) - 1}/{len(body)}"
        return reply

    video = response(clip)
    sound = response(track)
    sound.data = sound.data[: len(sound.data) // 2]
    control = Control()
    output = control.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False)
    adapter = Source(control.record)
    first = Wire(video, sound)
    adapter.session = first
    adapter.raw = {
        "duration": 9,
        "formats": [
            {"url": Reply.url, "protocol": "https"},
            {"url": Reply.url + "?old", "protocol": "https"},
        ],
    }
    with pytest.raises(DownloadError, match=Reason.INCOMPLETE.value):
        transfer(adapter, PLAN, output, control.record, control.work)
    assert control.work and control.work.has_video and not control.work.can_resume
    assert first.calls == ["bytes=0-", "bytes=0-"]
    new = Control()
    new.work = Work.load(asdict(control.work))
    new.restart_sound = True
    final = new.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False)
    next_sound = response(track)
    next_sound.url = Reply.url + "?new"
    retry = Wire(next_sound)
    adapter = Source(new.record)
    adapter.session = retry
    adapter.raw = {
        "duration": 123,
        "duration_is_estimate": True,
        "formats": [{}, {"url": next_sound.url, "protocol": "https"}],
    }
    transfer(adapter, PLAN, final, new.record, new.work)
    assert retry.calls == ["bytes=0-"] and new.work.complete
    assert [p.digest for p in new.work.points] == [
        sha256(p.read_bytes()).hexdigest() for p in (clip, track)
    ]
    facts = ffmpeg.verify(PLAN, final, 9)
    assert facts.audio == "aac" and facts.video == "h264" and facts.width == 1280
    truncated = tmp_path / "short-audio.mp4"
    subprocess.run(
        [
            directory() / "ffmpeg.exe",
            "-v",
            "error",
            "-nostdin",
            "-n",
            "-i",
            clip,
            "-t",
            "1",
            "-i",
            track,
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-c",
            "copy",
            truncated,
        ],
        check=True,
        timeout=20,
    )
    with pytest.raises(DownloadError, match=Reason.INVALID.value):
        ffmpeg.verify(PLAN, truncated, 9)


def test_known_size_and_stage_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from cvd.media.process import transfer

    out = tmp_path / "primary.bin"
    for status in (206, 200):
        response = Reply(BODY)
        if status == 200:
            response.status = 200
            response.headers = {}
        with pytest.raises(DownloadError, match=Reason.INCOMPLETE.value):
            transfer_http(
                Wire(response),
                {"url": Reply.url, "filesize": len(BODY) + 1},
                Stage.VIDEO,
                out,
                None,
                lambda _: None,
            )
        if status == 206:
            assert not out.exists()
    control = Control()
    file = control.prepare(tmp_path, MEDIA, PLAN, tmp_path / "out.mp4", False)
    adapter = Source(control.record)
    adapter.raw = {"formats": [{"url": Reply.url, "protocol": "https"}]}
    adapter.session = Wire(Reply(BODY))
    monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=len(BODY) + 1))
    with pytest.raises(DownloadError, match=Reason.SPACE.value):
        transfer(adapter, PLAN, file, control.record, control.work)
    assert not (file.parent / "primary.bin").exists()


def test_prefix_once_before_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cvd.media import http_stream
    from cvd.media.checkpoint import receipt

    path = tmp_path / "primary.bin"
    path.write_bytes(BODY[:4096])
    point = replace(
        receipt(path),
        complete=False,
        total=len(BODY),
        etag='"strong"',
        endpoint=sha256(Reply.url.encode()).hexdigest(),
    )
    wire = Wire(Reply(BODY[4096:], 4096))
    from cvd.media.checkpoint import read_prefix

    original = read_prefix
    calls: list[int] = []

    def count(*args: Any, **kw: Any) -> None:
        assert not wire.calls or len(calls) == 1
        original(*args, **kw)
        calls.append(args[0].tell())

    monkeypatch.setattr(http_stream, "read_prefix", count)

    def cancel() -> None:
        raise DownloadError(Reason.CANCELLED)

    with pytest.raises(DownloadError, match=Reason.CANCELLED.value):
        transfer_http(
            wire, {"url": Reply.url}, Stage.VIDEO, path, point, lambda _: None, check=cancel
        )
    assert not wire.calls
    transfer_http(wire, {"url": Reply.url}, Stage.VIDEO, path, point, lambda _: None)
    assert calls == [4096] and path.read_bytes() == BODY
    path.write_bytes(b"X" * 4096)
    with pytest.raises(DownloadError, match=Reason.RESUME.value):
        transfer_http(wire, {"url": Reply.url}, Stage.VIDEO, path, point, lambda _: None)
    assert len(wire.calls) == 1


def test_local_copy_reports_real_advances(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from threading import Event

    from cvd.media.process import copy_input, receive

    src = tmp_path / "source"
    src.write_bytes(b"v" * (4 * 1024**2 + 1))
    out = tmp_path / "target"
    now = 0.0

    def clock() -> float:
        nonlocal now
        now += 30
        return now

    ticks: list[Update] = []
    with monkeypatch.context() as m:
        m.setattr(time, "monotonic", clock)
        copy_input(src, out, ticks.append)
    assert [u.local_bytes for u in ticks] == [0, 1048576, 2097152, 3145728, 4194304, 4194305]
    assert all(u.copying and u.stage == Stage.VERIFY for u in ticks)
    assert out.read_bytes() == src.read_bytes()

    class Stuck:
        def poll(self, timeout: float) -> bool:
            return False

        def recv(self) -> object:
            raise AssertionError

        def send(self, obj: object) -> None:
            raise AssertionError

    with monkeypatch.context() as m:
        m.setattr(time, "monotonic", clock)
        with pytest.raises(DownloadError, match=Reason.TIMEOUT.value):
            receive(Stuck(), Event(), ticks.append)

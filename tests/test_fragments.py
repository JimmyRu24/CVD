"""Exercise the pinned native downloaders, not a mock RetryManager."""

import importlib
import multiprocessing
import socket
import ssl
import threading
import time
from collections import Counter
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from cvd.media import process
from cvd.media.models import DownloadError, Reason, Stage, Stream, Update
from cvd.media.source import Source, options

DASH = "http_dash_segments"
HLS = "m3u8_native"
BODY = bytes(range(256)) * 1024
LIST = b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\na.ts\n#EXTINF:1,\nb.ts\n#EXT-X-ENDLIST\n"


class Wire:
    def __init__(self) -> None:
        self.url = ""
        self.bad = "/b.ts"
        self.status = 0
        self.failures = 1
        self.requests: Counter[str] = Counter()
        self.updates: list[Update] = []
        self.inject: Exception | None = None
        self.cancel = False
        self.times: list[float] = []


@pytest.fixture
def wire() -> Iterator[Wire]:
    w = Wire()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            w.requests[self.path] += 1
            if self.path == w.bad:
                w.times.append(time.monotonic())
            fault = self.path == w.bad and w.requests[self.path] <= w.failures
            if fault and w.status:
                self.send_error(w.status)
                return
            body = LIST if self.path == "/list.m3u8" else BODY
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[:98304] if fault else body)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        w.url = f"http://127.0.0.1:{server.server_port}/"
        try:
            yield w
        finally:
            server.shutdown()
            thread.join()


def transfer(w: Wire, protocol: str, path: Path) -> None:
    def check() -> None:
        if w.cancel and w.times:
            raise DownloadError(Reason.CANCELLED)

    source = Source(w.updates.append, check=check)
    fmt: dict[str, Any] = {
        "url": w.url + ("list.m3u8" if protocol == HLS else "b.ts"),
        "protocol": protocol,
        "ext": "mp4",
        "format_id": "x",
    }
    if protocol == DASH:
        fmt["fragments"] = [{"url": w.url + x} for x in ("a.ts", "b.ts")]
    with importlib.import_module("yt_dlp").YoutubeDL(options(source.progress, False)) as session:
        source.session = session
        source.raw = {"id": "local", "title": "local", "formats": [fmt]}
        previous = session.urlopen

        def send(request: Any) -> Any:
            if w.inject and request.url.endswith(w.bad):
                w.requests[w.bad] += 1
                raise importlib.import_module("yt_dlp.networking.exceptions").TransportError(
                    cause=w.inject
                )
            return previous(request)

        session.urlopen = send
        try:
            source.download(Stream(0, "x", "mp4", "h264", "aac"), Stage.VIDEO, path)
        finally:
            assert session.params["retries"] == session.params["fragment_retries"] == 0
            assert session.urlopen is send


@pytest.mark.parametrize("protocol", [DASH, HLS])
@pytest.mark.parametrize("count", [1, 3, 4])
def test_body_cut(protocol: str, count: int, wire: Wire, tmp_path: Path) -> None:
    wire.failures = count
    path = tmp_path / "clip"
    if count == 4:
        with pytest.raises(DownloadError):
            transfer(wire, protocol, path)
        assert not path.exists()
    else:
        transfer(wire, protocol, path)
        assert path.read_bytes() == BODY * 2
        done = [u.downloaded for u in wire.updates if u.downloaded]
        assert done == sorted(done) and done[-1] == 2 * len(BODY)
    assert wire.requests["/a.ts"] == 1 and wire.requests["/b.ts"] == min(count + 1, 4)
    assert wire.requests["/list.m3u8"] == int(protocol == HLS)


@pytest.mark.parametrize("protocol", [DASH, HLS, "http"])
@pytest.mark.parametrize("status", [403, 404, 429, 503, 416, 408])
def test_rejection(protocol: str, status: int, wire: Wire, tmp_path: Path) -> None:
    wire.status = status
    with pytest.raises(DownloadError) as error:
        transfer(wire, protocol, tmp_path / "clip")
    assert error.value.detail and error.value.detail.status == status
    assert wire.requests[wire.bad] == 1


@pytest.mark.parametrize(
    "cause,reason",
    [
        (socket.gaierror(11001, "dns"), Reason.DNS),
        (ssl.SSLError("tls"), Reason.TLS),
        (ssl.SSLCertVerificationError("untrusted"), Reason.TLS),
        (type("ProxyError", (Exception,), {})(), Reason.PROXY),
    ],
)
@pytest.mark.parametrize("protocol", [DASH, HLS])
def test_network_policy(
    protocol: str, cause: Exception, reason: Reason, wire: Wire, tmp_path: Path
) -> None:
    wire.inject = cause
    with pytest.raises(DownloadError) as error:
        transfer(wire, protocol, tmp_path / "clip")
    assert error.value.reason == reason and wire.requests[wire.bad] == 1


@pytest.mark.parametrize("protocol", [DASH, HLS])
def test_unexpected_tls_eof_is_a_bounded_interruption(
    protocol: str, wire: Wire, tmp_path: Path
) -> None:
    wire.inject = importlib.import_module("yt_dlp.networking.exceptions").SSLError(
        cause=ssl.SSLEOFError("peer disconnected")
    )
    with pytest.raises(DownloadError) as error:
        transfer(wire, protocol, tmp_path / "clip")
    assert error.value.reason == Reason.INCOMPLETE
    assert wire.requests["/a.ts"] == 1 and wire.requests[wire.bad] == 4


@pytest.mark.parametrize("protocol", [DASH, HLS])
def test_cancel_before_retry(protocol: str, wire: Wire, tmp_path: Path) -> None:
    wire.cancel = True
    with pytest.raises(DownloadError) as error:
        transfer(wire, protocol, tmp_path / "clip")
    assert error.value.reason == Reason.CANCELLED and wire.requests[wire.bad] == 1


@pytest.mark.parametrize("protocol", ["http", HLS])
def test_no_retry(protocol: str, wire: Wire, tmp_path: Path) -> None:
    if protocol == HLS:
        wire.bad = "/list.m3u8"
        wire.status = 503
    with pytest.raises(DownloadError):
        transfer(wire, protocol, tmp_path / "clip")
    assert wire.requests == {wire.bad: 1}


def test_silent_channel_expires() -> None:
    receive, send = multiprocessing.Pipe(duplex=False)
    with receive, send, pytest.raises(DownloadError) as caught:
        send.send(Update(Stage.VIDEO, downloaded=11))
        process.receive(receive, threading.Event(), lambda _: None, timeout=0.25)
    assert caught.value.reason == Reason.TIMEOUT


def test_replayed_prefix_is_not_new_progress() -> None:
    updates: list[Update] = []
    source = Source(updates.append)
    source.stage = Stage.VIDEO
    for done in (12000, 5000, 13500):
        source.last = time.monotonic() - 1
        source.progress({"status": "downloading", "fragment_index": 1, "downloaded_bytes": done})
    assert [u.downloaded for u in updates] == [12000, 13500]


def test_reserved_fragment_names(tmp_path: Path) -> None:
    from cvd.media.files import fragment_files

    root = tmp_path / "scratch"
    root.mkdir()
    before = root / "primary.bin.part-Frag2"
    before.write_bytes(b"existing")
    with pytest.raises(DownloadError), fragment_files(root):
        pytest.fail("A previously occupied fragment must not be used")
    assert before.read_bytes() == b"existing"
    before.unlink()
    with fragment_files(root):
        (root / "notes").write_bytes(b"untouched")
        (root / "sound.bin.part-Frag7").hardlink_to(root / "notes")
        for name in (
            "primary.bin.part-Frag12.part",
            "sound.bin.ytdl",
            "sound.bin.part",
            "primary.bin.part-Fragx",
        ):
            (root / name).write_bytes(b"data")
    assert {p.name for p in root.iterdir()} == {
        "notes",
        "primary.bin.part-Fragx",
        "sound.bin.part-Frag7",
    }

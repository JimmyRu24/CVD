"""Loopback HTTP origin, bounded forwarding proxy and SOCKS5 handshake."""

import asyncio
import importlib
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from cvd.media.binaries import directory
from cvd.media.http_stream import transfer_http
from cvd.media.models import Stage, Stream, Update
from cvd.media.routing import Pacer
from cvd.media.source import Source, options
from cvd.network import DNS, KIB, MIB, Network, Proxy
from cvd.settings import Settings, SettingsStore
from cvd.tui import CvdApp
from cvd.tui.download import DownloadPanel
from cvd.tui.transfer import View


class Lab:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.url = ""
        self.address = ""
        self.hops: list[tuple[str, str, str, str]] = []
        self.tunnels: list[str] = []
        self.refuse = False
        self.requests = 0


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    path = tmp_path_factory.mktemp("network") / "clip.mp4"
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
            "testsrc2=size=640x360:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "5",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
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
def lab(sample: bytes) -> Iterator[Lab]:
    wire = Lab(sample)

    class Quiet(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

    class Origin(Quiet):
        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            header = self.headers.get("Range", "")
            wire.hops.append(
                (
                    path,
                    self.headers.get("X-Test-Proxy", "direct"),
                    header,
                    self.headers.get("If-Range", ""),
                )
            )
            if path == "/redirect.mp4":
                self.send_response(302)
                self.send_header("Location", wire.url + "clip.mp4")
                self.end_headers()
                return
            start = int(header[6:].split("-")[0]) if header.startswith("bytes=") else 0
            payload = wire.data
            if path == "/playlist.m3u8":
                payload = (
                    b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n"
                    b"#EXTINF:2,\na.ts\n#EXTINF:2,\nb.ts\n#EXT-X-ENDLIST\n"
                )
            self.send_response(206 if header else 200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(payload) - start))
            self.send_header("ETag", '"stable"')
            self.send_header("Accept-Ranges", "bytes")
            if header:
                self.send_header(
                    "Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}"
                )
            self.end_headers()
            with suppress(OSError):
                self.wfile.write(payload[start:])

    class Forward(Quiet):
        def handle(self) -> None:
            self.channel = "HTTP"
            self.connection.settimeout(8)
            if self.connection.recv(1, socket.MSG_PEEK) == b"\x05":
                self.channel = "SOCKS"
                assert self.rfile.read(2) == b"\x05\x01"
                assert self.rfile.read(1) == b"\0"
                self.wfile.write(b"\x05\0")
                assert self.rfile.read(3) == b"\x05\x01\0"
                kind = self.rfile.read(1)
                if kind == b"\x03":
                    target = self.rfile.read(self.rfile.read(1)[0]).decode()
                else:
                    assert kind == b"\x01" and self.rfile.read(4) == b"\x7f\0\0\x01"
                    target = "127.0.0.1"
                port = struct.unpack("!H", self.rfile.read(2))[0]
                assert port == origin.server_port and target in ("localhost", "127.0.0.1")
                wire.tunnels.append(target)
                self.wfile.write(b"\x05\0\0\x01\x7f\0\0\x01\0\0")
            super().handle()

        def do_CONNECT(self) -> None:
            wire.requests += 1
            self.send_error(407)

        def do_GET(self) -> None:
            wire.requests += 1
            if wire.refuse:
                self.send_error(407)
                return
            target = urlsplit(self.path)
            if self.channel == "HTTP":
                assert (
                    target.hostname in ("localhost", "127.0.0.1")
                    and target.port == origin.server_port
                )
            conn = HTTPConnection("127.0.0.1", origin.server_port, timeout=8)
            headers = {
                "X-Test-Proxy": self.channel,
                "User-Agent": self.headers.get("User-Agent", ""),
            }
            for key in ("Range", "If-Range"):
                if key in self.headers:
                    headers[key] = self.headers[key]
            try:
                conn.request("GET", target.path, headers=headers)
                reply = conn.getresponse()
                self.send_response(reply.status)
                for key, value in reply.getheaders():
                    self.send_header(key, value)
                self.end_headers()
                while data := reply.read(65536):
                    self.wfile.write(data)
            except OSError:
                pass
            finally:
                conn.close()

    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Origin) as origin,
        ThreadingHTTPServer(("127.0.0.1", 0), Forward) as proxy,
    ):
        wire.url = f"http://127.0.0.1:{origin.server_port}/"
        wire.address = f"http://127.0.0.1:{proxy.server_port}"
        threads = [
            threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            for server in (origin, proxy)
        ]
        for t in threads:
            t.start()
        try:
            yield wire
        finally:
            origin.shutdown()
            proxy.shutdown()
            for t in threads:
                t.join(3)


def save(configured: Settings, data_root: Path, network: Network) -> None:
    store = SettingsStore(data_root / "settings.json")
    store.load()
    store.save(replace(configured, network=network))


def cli(wire: Lab, *args: str) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "cvd", *args, wire.url + "redirect.mp4?token=private92"],
        capture_output=True,
        timeout=40,
    )
    output = (proc.stdout + proc.stderr).decode("utf-8")
    assert wire.address not in output and "private92" not in output and "Traceback" not in output
    return proc.returncode, output


@pytest.mark.parametrize("kind", ["HTTP", "SOCKS"])
@pytest.mark.parametrize("dns", [DNS.SYSTEM, DNS.GOOGLE])
def test_proxy_cli(
    dns: DNS,
    lab: Lab,
    configured: Settings,
    data_root: Path,
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.setenv("NO_PROXY", "*")
    address = lab.address if kind == "HTTP" else lab.address.replace("http:", "socks5:")
    monkeypatch.setenv("CVD_DNS_TRACE", "1")
    save(configured, data_root, Network(Proxy.MANUAL, address, MIB, dns))
    for args in (("--list",), ("-q", "best")):
        lab.hops.clear()
        code, output = cli(lab, *args)
        assert code == 0 and "CVD DNS" not in output, (output, lab.hops)
        assert lab.hops[0][0] == "/redirect.mp4" and all(h[1] == kind for h in lab.hops)
        assert sum(h[0] == "/clip.mp4" for h in lab.hops) >= (2 if args[0] == "--list" else 3)
        print(kind, args, len(lab.hops))
    assert bool(lab.tunnels) == (kind == "SOCKS")
    assert configured.download_directory
    (saved,) = configured.download_directory.iterdir()
    assert saved.stat().st_size > 10000
    for p in data_root.rglob("*"):
        if p.is_file() and p.name != "settings.json":
            assert address.encode() not in p.read_bytes() and b"private92" not in p.read_bytes()


def test_proxy_refusal(
    lab: Lab, configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONUTF8", "1")
    lab.refuse = True
    save(configured, data_root, Network(Proxy.MANUAL, lab.address))
    code, output = cli(lab, "--list")
    assert code == 1 and "Прокси отклонил" in output and not lab.hops and lab.requests == 1, output
    lab.url = lab.url.replace("http://", "https://")
    code, output = cli(lab, "--list")
    assert code == 1 and "Прокси отклонил" in output and not lab.hops and lab.requests == 2, output
    lab.url = lab.url.replace("https://", "http://")
    save(configured, data_root, Network(Proxy.MANUAL, "http://127.0.0.1:1"))
    code, output = cli(lab, "--list")
    assert code == 1 and "к прокси" in output and not lab.hops, output


def test_proxy_tui(
    lab: Lab, configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("cvd.network.windows_proxy", lambda: lab.address)
    save(configured, data_root, Network(Proxy.SYSTEM, rate=KIB))

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.press("enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = lab.url + "clip.mp4"
            await pilot.press("enter")

            async def until(view: View) -> None:
                async with asyncio.timeout(25):
                    while panel.view != view:
                        assert not panel.failure, (
                            panel.failure,
                            panel.failure.detail if panel.failure else None,
                        )
                        await pilot.pause(0.05)

            await until(View.VIDEO)
            await pilot.press("enter")
            await until(View.WORK)
            async with asyncio.timeout(10):
                while not panel.update.resumable:
                    assert not panel.failure
                    await pilot.pause(0.05)
            assert panel.transfer and panel.transfer.request.network.rate == KIB
            app.accept(
                replace(
                    configured,
                    network=Network(Proxy.MANUAL, lab.address.replace("http:", "socks5:"), MIB),
                )
            )
            assert panel.transfer.request.network.mode == Proxy.SYSTEM
            start = time.monotonic()
            await pilot.press("p")
            await until(View.PAUSED)
            assert time.monotonic() - start < 2.0
            assert len(lab.hops) >= 3 and all(h[1] == "HTTP" for h in lab.hops)
            boundary = len(lab.hops)
            await pilot.press("p")
            await until(View.DONE)
            tail = lab.hops[boundary:]
            assert len(tail) >= 3 and all(h[1] == "SOCKS" for h in tail)
            assert tail[-1][2] not in ("", "bytes=0-") and not tail[-1][3]
            print("TUI hops before/after", boundary, len(tail), tail[-1][2])
            assert panel.result and panel.result.path.read_bytes() == lab.data

    asyncio.run(run())


def test_rates(lab: Lab, tmp_path: Path) -> None:
    lab.data = bytes(range(256)) * 8192
    rate = 512 * KIB

    def measure(native: bool) -> float:
        ydl = importlib.import_module("yt_dlp").YoutubeDL
        path = tmp_path / ("native" if native else "range")
        updates: list[Update] = []
        source = Source(updates.append, Network(rate=rate))
        fmt = {"url": lab.url + "clip.mp4", "protocol": "http", "ext": "mp4", "format_id": "x"}
        with ydl(options(source.progress, False)) as session:
            start = time.monotonic()
            if native:
                source.session = session
                source.raw = {"id": "local", "title": "local", "formats": [fmt]}
                source.download(Stream(0, "x", "mp4", "h264", "aac"), Stage.VIDEO, path)
            else:
                transfer_http(
                    session,
                    fmt,
                    Stage.VIDEO,
                    path,
                    None,
                    updates.append,
                    pacer=Pacer(rate, lambda: None),
                )
            duration = time.monotonic() - start
        assert path.read_bytes() == lab.data
        measured = len(lab.data) / duration
        print("yt-dlp" if native else "range", len(lab.data), duration, measured)
        assert 0.85 * rate < measured < 1.10 * rate
        return duration

    with ThreadPoolExecutor(max_workers=2) as pool:
        durations = list(pool.map(measure, [True, False]))
    assert max(durations) < 5


def test_segments(lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("no_proxy", " ")
    network = Network(Proxy.MANUAL, lab.address, 512 * KIB)
    lab.data = bytes(range(256)) * 2048
    path = tmp_path / "segments"
    source = Source(lambda _: None, network)
    fmt = {
        "url": lab.url + "playlist.m3u8",
        "protocol": "m3u8_native",
        "ext": "mp4",
        "format_id": "x",
    }
    with importlib.import_module("yt_dlp").YoutubeDL(
        options(source.progress, False, network)
    ) as session:
        source.session = session
        source.raw = {"id": "local", "title": "local", "formats": [fmt]}
        start = time.monotonic()
        source.download(Stream(0, "x", "mp4", "h264", "aac"), Stage.VIDEO, path)
        duration = time.monotonic() - start
    assert path.read_bytes() == lab.data * 2
    print("HLS duration", duration)
    assert 1.75 < duration < 3.5
    assert [(h[0], h[1]) for h in lab.hops] == [
        (p, "HTTP") for p in ("/playlist.m3u8", "/a.ts", "/b.ts")
    ]


def test_cancel_slow(lab: Lab, configured: Settings, data_root: Path) -> None:
    save(configured, data_root, Network(rate=KIB))

    async def run() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            await pilot.press("enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = lab.url + "clip.mp4"
            async with asyncio.timeout(16):
                await pilot.press("enter")
                while panel.view != View.VIDEO:
                    assert not panel.failure
                    await pilot.pause(0.05)
                await pilot.press("enter")
                while not panel.update.resumable:
                    assert not panel.failure
                    await pilot.pause(0.05)
                assert bool(app.animation.busy)
                start = time.monotonic()
                await pilot.press("x", "down", "enter")
                while str(panel.view) != View.CANCELLED:
                    await pilot.pause(0.05)
                assert time.monotonic() - start < 2.0 and not app.animation.busy

    asyncio.run(run())
    assert configured.download_directory and not list(configured.download_directory.iterdir())
    assert not (data_root / "history.db").exists()


def test_dns_cli_bridge(
    lab: Lab, configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CVD_DNS_TRACE", "1")
    save(configured, data_root, Network(dns=DNS.GOOGLE))
    for args in (("--list",), ("-q", "best")):
        lab.hops.clear()
        code, output = cli(lab, *args)
        assert code == 0 and "CVD DNS" not in output
        assert all(hop[1] == "direct" for hop in lab.hops)
        assert len(lab.hops) >= 3
    assert configured.download_directory
    (saved,) = configured.download_directory.iterdir()
    assert saved.stat().st_size > 10000

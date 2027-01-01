"""Regression cases for provider boundaries and per-track progress."""

import importlib
import socket
import ssl
import threading
import time
from contextlib import suppress
from dataclasses import asdict, replace
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from urllib.error import URLError

import pytest

from cvd.download_cli import Console
from cvd.media import process
from cvd.media.diagnostics import classify, explanation, report
from cvd.media.models import (
    DownloadError,
    Failure,
    Platform,
    Reason,
    Size,
    Stage,
    Stream,
    Transport,
    Update,
)
from cvd.media.source import Source, failure
from cvd.settings import Language
from cvd.tui.archive import restored_detail


@pytest.mark.parametrize("expected", [None, Size(5_000_000)])
def test_one_block_estimate(expected: Size | None) -> None:
    updates: list[Update] = []
    source = Source(updates.append)
    source.stage = Stage.AUDIO
    source.expected = expected
    source.progress(
        {
            "status": "downloading",
            "downloaded_bytes": 1024,
            "total_bytes_estimate": 1024,
            "speed": 477,
            "eta": 1,
        }
    )
    (update,) = updates
    assert update.total == expected
    label = Console(Language.EN, False).status(update)
    assert "1.0 KB" in label and "477 B/s" in label and "~1.0 KB" not in label
    assert ("%" in label) == bool(expected)
    assert "00:01" not in label


@pytest.mark.parametrize(
    ("cause", "name"),
    [
        (socket.gaierror(11001, "private09"), "dns"),
        (ConnectionResetError(10054, "private09"), "reset"),
        (TimeoutError("private09"), "timeout"),
        (ssl.SSLError("private09"), "tls"),
    ],
)
def test_wrapped(cause: Exception, name: str) -> None:
    yt = importlib.import_module("yt_dlp.utils")
    errors = importlib.import_module("yt_dlp.networking.exceptions")
    inner = errors.TransportError(cause=URLError(cause))
    wrapper = yt.DownloadError("private09", exc_info=(type(inner), inner, None))
    wrapper.__cause__ = wrapper
    assert failure(wrapper, Reason.STREAM).value == name


@pytest.mark.parametrize(
    "stage", [Stage.AUDIO, Stage.VIDEO, Stage.ENCODE, Stage.MERGE, Stage.VERIFY]
)
def test_untrusted_progress(stage: Stage) -> None:
    label = Console(Language.EN, False).status(Update(stage, 2048, Size(1024, True), 477, 45))
    assert "%" not in label and " / " not in label and "00:45" not in label
    assert ("477 B/s" in label) == (stage in (Stage.AUDIO, Stage.VIDEO))


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (403, Reason.FORBIDDEN),
        (404, Reason.NOT_FOUND),
        (429, Reason.RATE),
        (500, Reason.SERVER),
        (503, Reason.SERVER),
        (504, Reason.SERVER),
    ],
)
def test_http_details(status: int, reason: Reason) -> None:
    errors = importlib.import_module("yt_dlp.networking.exceptions")
    response = SimpleNamespace(
        status=status, reason="private09", headers={"Retry-After": "38", "Cookie": "private09"}
    )
    nested = errors.HTTPError(response)
    wrapper = importlib.import_module("yt_dlp.utils").ExtractorError("private09", cause=nested)
    fact = classify(wrapper, Reason.STREAM)
    assert fact.status == status and fact.reason == reason
    assert fact.retry_after == (38 if status == 429 else None)
    if status == 429:
        response.headers["Retry-After"] = "10 garbage"
        assert classify(wrapper, Reason.STREAM).retry_after is None
    detail = replace(
        fact,
        stage=Stage.AUDIO,
        transport=Transport.FRAGMENTS,
        platform=Platform.YOUTUBE,
        downloaded=1024,
        speed=477,
    )
    old = restored_detail(reason, asdict(detail))
    assert old == replace(detail, retry_after=None) and restored_detail(reason, None) is None
    error = DownloadError(reason, Path("private09"), detail=detail)
    text = report(error, True)
    assert "private09" not in text and "bytes=1024" in text and "bytes_per_s=477" in text
    assert f"http={status}" in text and "platform=youtube" in text
    assert "transport=fragments" in text and "stage=audio" in text
    for language in Language:
        console = Console(language, False)
        message = explanation(error, console.t, console.t("reason." + reason.value))
        assert console.t("stage.audio") in message
        assert ("38" in message) == (status == 429)
        if status == 403:
            assert "403" in message and "login" not in message and "истёк" not in message


def test_http_date(monkeypatch: pytest.MonkeyPatch) -> None:
    from email.message import Message
    from urllib.error import HTTPError

    headers = Message()
    headers["Retry-After"] = formatdate(1700000061, usegmt=True)
    err = HTTPError("https://private09", 429, "private09", headers, None)
    with err, monkeypatch.context() as m:
        m.setattr(time, "time", lambda: 1700000000)
        assert classify(err, Reason.STREAM).retry_after == 61


def test_chain_bounds_and_unknown() -> None:
    class Wrapped(Exception):
        source_error: BaseException

    cause = Wrapped("private09")
    cause.source_error = socket.gaierror(11001, "private09")
    cause.__context__ = cause
    assert classify(cause, Reason.STREAM) == Failure(Reason.DNS, code=11001)
    for _ in range(20):
        cause = Wrapped(cause)
    assert failure(cause, Reason.STREAM) == Reason.STREAM
    assert failure(RuntimeError("https://private09/?key=timeout"), Reason.STREAM) == Reason.STREAM
    assert failure(ValueError("Requested format is not available"), Reason.STREAM) == Reason.QUALITY
    assert (
        failure(
            importlib.import_module("yt_dlp.utils").ExtractorError("private09"), Reason.UNAVAILABLE
        )
        == Reason.EXTRACT
    )
    assert (
        failure(
            importlib.import_module("yt_dlp.networking.exceptions").CertificateVerifyError(
                cause="private09"
            ),
            Reason.STREAM,
        )
        == Reason.TLS
    )


def test_progress_scopes(tmp_path: Path) -> None:
    updates: list[Update] = []
    adapter = Source(updates.append)
    adapter.stage = Stage.VIDEO

    def send(done: int, **extra: object) -> None:
        adapter.last = 0
        adapter.progress(
            {"status": "downloading", "downloaded_bytes": done, "speed": 64, "eta": 11, **extra}
        )

    send(1024, total_bytes_estimate=4096, fragment_count=4, fragment_index=1)
    assert updates[-1].total == Size(4096, True)
    send(2048, total_bytes_estimate=1800, fragment_index=2)
    assert not updates[-1].total and not updates[-1].eta
    send(2048, total_bytes_estimate=4096, fragment_index=2)
    assert not updates[-1].total and updates[-1].downloaded == 2048
    send(2048, total_bytes=4096)
    send(2048, total_bytes_estimate=2048)
    assert updates[-1].total == Size(4096) and updates[-1].eta == 32
    send(24, fragment_info_dict={}, total_bytes=30)
    send(24, max_progress=2, total_bytes=30)
    assert len(updates) == 5

    class Session:
        def urlopen(self) -> None:
            raise AssertionError

        def dl(self, path: str, data: object) -> tuple[bool, None]:
            send(8, fragment_index=0, total_bytes=8, total_bytes_estimate=8)
            Path(path).write_bytes(b"test")
            return True, None

    adapter.session = Session()
    adapter.raw = {
        "id": "safe",
        "formats": [{"protocol": "m3u8_native", "url": "https://example.invalid"}],
    }
    adapter.download(
        Stream(0, "id", "mp4", "", "aac", size=Size(20)), Stage.AUDIO, tmp_path / "track"
    )
    assert updates[-1] == Update(Stage.AUDIO, 8, Size(20), 64, 12 / 64)
    assert adapter.transport == Transport.FRAGMENTS
    other = Source(updates.append)
    other.stage = Stage.VIDEO
    other.progress({"status": "downloading", "downloaded_bytes": 16, "total_bytes": 32})
    assert updates[-1].total == Size(32)


def test_failed_ipc() -> None:
    detail = Failure(Reason.DNS, Stage.METADATA, code=11001)

    class Channel:
        def send(self, obj: object, /) -> None:
            raise AssertionError

        def recv(self) -> object:
            return detail

        def poll(self, timeout: float, /) -> bool:
            return True

    with pytest.raises(DownloadError) as err:
        process.receive(Channel(), threading.Event(), lambda _: None)
    assert err.value.detail == detail
    assert "system=11001" in report(err.value, False)


def test_primary_survives_cleanup(tmp_path: Path) -> None:
    from cvd.media.http_stream import transfer_http

    class Reply:
        status = 200
        headers: ClassVar[dict[str, str]] = {"Content-Length": "1234"}
        url = "https://example.invalid"

        def read(self, n: int) -> bytes:
            raise ConnectionResetError(10054, "private09")

        def close(self) -> None:
            raise OSError("private09")

    with pytest.raises(ConnectionResetError) as err:
        transfer_http(
            SimpleNamespace(urlopen=lambda _: Reply()),
            {"url": Reply.url},
            Stage.AUDIO,
            tmp_path / "track",
            None,
            lambda _: None,
        )
    assert classify(err.value, Reason.STREAM) == Failure(Reason.RESET, code=10054)


@pytest.mark.parametrize("during_read", [False, True])
def test_provider_flattens_error(tmp_path: Path, during_read: bool) -> None:
    class Response:
        def read(self) -> bytes:
            raise ConnectionResetError(10054, "private09")

    class Session:
        def urlopen(self) -> Response:
            if during_read:
                return Response()
            raise importlib.import_module("yt_dlp.networking.exceptions").HTTPError(
                SimpleNamespace(status=503, reason="private09", headers={})
            )

        def dl(self, path: str, data: object) -> None:
            with suppress(Exception):
                self.urlopen().read()
            raise ValueError("private09")

    source = Source(lambda _: None)
    source.session = Session()
    source.raw = {
        "id": "safe",
        "formats": [{"protocol": "ism", "url": "https://example.invalid"}],
    }
    with pytest.raises(DownloadError) as err:
        source.download(Stream(0, "id", "mp4", "", "aac"), Stage.AUDIO, tmp_path / "track")
    expected = (
        Failure(Reason.RESET, code=10054) if during_read else Failure(Reason.SERVER, status=503)
    )
    assert err.value.detail == expected


def test_queue_unknown_progress(configured: object) -> None:
    import asyncio

    from cvd.media.models import Request
    from cvd.tui import CvdApp
    from cvd.tui.queue import QueuePanel
    from cvd.tui.session import Item
    from cvd.tui.transfer import Transfer, View

    async def run() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            await pilot.press("home", "down", "down", "down", "enter")
            panel = app.screen.query_one(QueuePanel)
            item = Item(
                Transfer(Request("https://example.invalid"), None, app.session.deliver), View.WORK
            )
            item.update = Update(Stage.AUDIO, 1024, Size(1024, True), 477, 15)
            label = panel.status(item, 45)
            assert "1.0 KB" in label and f"477 B/{app.t('download.second')}" in label
            assert "%" not in label
            item.update = Update(Stage.AUDIO, 1024, Size(4096), 477, 7)
            assert "25%" in panel.status(item, 45)

    asyncio.run(run())

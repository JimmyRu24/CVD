"""Application boundary, error mapping, cancellation and filesystem ownership."""

import errno
import os
import runpy
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from cvd.domain import JobState
from cvd.download_cli import Console
from cvd.i18n import catalog
from cvd.media import engine, ffmpeg, files, process, source
from cvd.media.binaries import FFMPEG
from cvd.media.models import (
    DownloadError,
    Media,
    Plan,
    Progress,
    Reason,
    Request,
    Result,
    Size,
    Stage,
    Stream,
    Update,
)
from cvd.media.selection import qualities, video_plan
from cvd.settings import Language

URL = "https://example.invalid/watch?token=private51"
VIDEO = Stream(0, "v", "mp4", "avc1", "aac", 640, 360, 30, Size(40))
INFO = Media("id", "Тест", "author", "Test", 10, (VIDEO,))


class Channel:
    def __init__(self) -> None:
        self.commands: list[object] = []
        self.reply: object = INFO

    def send(self, obj: object, /) -> None:
        self.commands.append(obj)
        if isinstance(obj, tuple):
            plan, output = obj
            assert isinstance(plan, Plan)
            output.write_bytes(b"ready")
            self.reply = Stage.VERIFY

    def poll(self, timeout: float, /) -> bool:
        return True

    def recv(self) -> object:
        return self.reply


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch) -> Channel:
    data = Channel()

    @contextmanager
    def worker() -> Iterator[Channel]:
        yield data

    monkeypatch.setattr(engine, "worker", worker)
    return data


def test_analysis_once_and_events(channel: Channel, tmp_path: Path) -> None:
    events: list[Progress] = []
    result = engine.run(
        Request(URL, quality="best"), tmp_path, Console(Language.RU, False), events.append
    )
    assert isinstance(result, Result)
    assert result.path == tmp_path / "Тест.mp4" and result.path.read_bytes() == b"ready"
    assert result.job.state == JobState.COMPLETED
    assert channel.commands[0] == URL and len(channel.commands) == 2
    assert [ev.update.stage for ev in events] == [
        Stage.ANALYSIS,
        Stage.METADATA,
        Stage.CHOICE,
        Stage.PREPARE,
        Stage.VERIFY,
        Stage.VERIFY,
        Stage.DONE,
    ]
    assert [ev.update.local_bytes for ev in events[-3:-1]] == [0, 5]
    assert not list(tmp_path.glob(".cvd-*"))


def test_list_never_requests_a_transfer(channel: Channel) -> None:
    assert (
        engine.run(Request(URL, list_only=True), None, Console(Language.EN, False), lambda _: None)
        == INFO
    )
    assert channel.commands == [URL]


def test_denied_commit_keeps_verified_file(
    tmp_path: Path, channel: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: Path, target: Path) -> None:
        raise PermissionError

    monkeypatch.setattr(Path, "rename", refuse)
    events: list[Progress] = []
    with pytest.raises(DownloadError) as err:
        engine.run(
            Request(URL, quality="360"), tmp_path, Console(Language.EN, False), events.append
        )
    path = err.value.recovery
    assert path and path.is_relative_to(tmp_path) and path.read_bytes() == b"ready"
    assert events[-1].job.state == JobState.FAILED
    assert not (tmp_path / "Тест.mp4").exists()


def test_collision_during_publication(tmp_path: Path) -> None:
    target = tmp_path / "Новости.mp4"
    assert not files.occupied(target)
    target.write_bytes(b"racing")
    first = tmp_path / "Новости (1).mp4"
    first.write_bytes(b"older")
    with files.workspace(tmp_path) as root:
        ready = root / "ready.mp4"
        ready.write_bytes(b"new")
        with pytest.raises(DownloadError) as err:
            files.publish(ready, target, False)
        assert err.value.reason == Reason.DUPLICATE and ready.is_file()
        result = files.publish(ready, target, True)
        assert result == tmp_path / "Новости (2).mp4" and result.read_bytes() == b"new"
    assert target.read_bytes() == b"racing" and first.read_bytes() == b"older"
    assert not root.exists()


@pytest.mark.parametrize(
    "title",
    [
        "../foo",
        r"..\..\secret",
        "/abs/:drive",
        "NUL",
        "con.txt",
        "COM1",
        "lpt9.TXT",
        'A<>:"/\\|?*',
        "a\x00b",
        " . ",
        "音楽" * 230,
    ],
)
def test_windows_names(tmp_path: Path, title: str) -> None:
    path = files.destination(tmp_path, title, "mp4")
    assert path.parent == tmp_path and path.suffix == ".mp4"
    assert len(path.name.encode("utf-16le")) <= 370 and path.stem
    assert not set('<>:"/\\|?*\x00').intersection(path.stem)
    assert path.name.split(".")[0].lower() not in {"con", "nul", "com1", "lpt9"}
    assert files.safe_stem("Кино 東京 [red]") == "Кино 東京 [red]"


def test_invalid_destination_and_permissions(tmp_path: Path) -> None:
    with pytest.raises(DownloadError):
        files.destination(tmp_path, "media", "../out")
    with pytest.raises(DownloadError) as err:
        files.destination(tmp_path / "absent", "media", "mp4")
    assert err.value.reason == Reason.FOLDER
    assert files.file_error(OSError(errno.ENOSPC, "full")) == Reason.SPACE
    assert files.file_error(PermissionError()) == Reason.PERMISSION


@pytest.mark.parametrize(
    ("cause", "reason"),
    [
        (ConnectionRefusedError(), Reason.NETWORK),
        (TimeoutError(), Reason.TIMEOUT),
        (ValueError("HTTP Error 429"), Reason.RATE),
        (ValueError("video has been removed"), Reason.REMOVED),
        (ValueError("sign in"), Reason.LOGIN),
        (ValueError("Unsupported URL"), Reason.SITE),
        (ValueError("DRM protected"), Reason.RESTRICTED),
        (ValueError(URL), Reason.UNAVAILABLE),
    ],
)
def test_safe_reasons(cause: Exception, reason: Reason) -> None:
    assert source.failure(cause, Reason.UNAVAILABLE) == reason
    assert "private51" not in str(DownloadError(reason))


def test_messages_cover_protocol() -> None:
    for language in Language:
        table = catalog(language)
        for stage in Stage:
            assert table["stage." + stage]
        for reason in Reason:
            assert table["reason." + reason]


def test_no_retry_or_user_configuration() -> None:
    params = source.options(lambda _: None, True)
    for name in ("retries", "fragment_retries", "extractor_retries", "file_access_retries"):
        assert params[name] == 0
    assert params["noplaylist"] and params["playlist_items"] == "1"
    assert not params["skip_unavailable_fragments"] and not params["cachedir"]
    assert params["proxy"] == "" and not params["geo_bypass"] and not params["remote_components"]
    assert not params.get("cookiesfrombrowser") and not params.get("cookiefile")
    assert not params["enable_file_urls"] and params["socket_timeout"] > 0
    assert Path(params["js_runtimes"]["deno"]["path"]).is_absolute()
    assert not source.options(lambda _: None, False)["js_runtimes"]


def test_expired_and_non_http_streams() -> None:
    for url, reason in (
        ("https://cdn.invalid/f?expire=1000000000", Reason.EXPIRED),
        ("file:///C:/test.mp4", Reason.STREAM),
    ):
        with pytest.raises(DownloadError) as err:
            source.Source.validate_stream({"protocol": "https", "url": url})
        assert err.value.reason is reason


def test_hook_and_unknown_totals() -> None:
    messages: list[Update] = []
    adapter = source.Source(messages.append)
    adapter.stage = Stage.AUDIO
    adapter.progress({"status": "downloading", "downloaded_bytes": 1234, "speed": 5000})
    adapter.progress({"status": "finished", "downloaded_bytes": 5000, "total_bytes": 5000})
    assert messages[0].total is None and messages[0].speed == 5000
    console = Console(Language.EN, False)
    first = console.status(messages[0])
    assert "%" not in first and "KB/s" in first
    assert "100.0%" in console.status(messages[-1])
    estimated = console.status(Update(Stage.VIDEO, 50, Size(100, True), 32, 9))
    assert "~50.0%" in estimated and "00:09" in estimated


def test_stop_before_and_during_wait(channel: Channel) -> None:
    events: list[Progress] = []
    stop = threading.Event()
    stop.set()
    with pytest.raises(DownloadError) as err:
        engine.run(
            Request(URL, list_only=True), None, Console(Language.RU, False), events.append, stop
        )
    assert err.value.reason == Reason.CANCELLED and not channel.commands
    assert events[-1].job.state == JobState.CANCELLED
    with pytest.raises(DownloadError) as timeout:
        process.receive(channel, threading.Event(), lambda _: None, timeout=-1)
    assert timeout.value.reason == Reason.TIMEOUT


def test_required_tool_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = source.Source(lambda _: None)
    for present, reason in [(False, Reason.FFMPEG), (True, Reason.JS)]:

        def available(package: object, exists: bool = present) -> bool:
            return exists and package == FFMPEG

        monkeypatch.setattr(source, "installed", available)
        with pytest.raises(DownloadError) as err, adapter.open("https://youtu.be/BaW_jenozKc"):
            pytest.fail("No network access expected")
        assert err.value.reason == reason


@pytest.mark.parametrize(
    "streams",
    [
        [],
        [{"codec_type": "video", "codec_name": "h264"}],
        [{"codec_type": "audio", "codec_name": "aac"}],
        [{"codec_type": "video", "disposition": {"attached_pic": 1}}, {"codec_type": "audio"}],
    ],
)
def test_verification_rejects_missing_tracks(
    tmp_path: Path, streams: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "test.mp4"
    output.write_bytes(b"x")
    monkeypatch.setattr(
        ffmpeg, "probe", lambda _: {"format": {"format_name": "mp4"}, "streams": streams}
    )
    with pytest.raises(DownloadError) as err:
        ffmpeg.verify(video_plan(qualities(INFO)[0], False), output)
    assert err.value.reason == Reason.INVALID


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")
def test_windows_tree_stops_only_owned_processes() -> None:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    child_code = (
        "import sys,subprocess;sys.stdin.readline();"
        "p=subprocess.Popen([sys.executable,'-I','-c','import time;time.sleep(15)']);"
        "print(p.pid,flush=True);p.wait()"
    )
    with subprocess.Popen(
        [sys.executable, "-I", "-c", child_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        assert proc.stdin and proc.stdout
        handle = None
        try:
            owner = kernel.OpenProcess(0x101, False, proc.pid)
            assert owner
            try:
                close = process.assign(owner)
            finally:
                kernel.CloseHandle(wintypes.HANDLE(owner))
            try:
                proc.stdin.write("go\n")
                proc.stdin.flush()
                pid = int(proc.stdout.readline())
                handle = kernel.OpenProcess(0x100000, False, pid)
                assert handle and kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 258
            finally:
                close()
            assert kernel.WaitForSingleObject(wintypes.HANDLE(handle), 3000) == 0
            proc.wait(timeout=3)
        finally:
            if handle:
                kernel.CloseHandle(wintypes.HANDLE(handle))
            if proc.poll() is None:
                proc.kill()
    assert os.getpid() != pid


def test_setup_rejects_bad_cache_and_foreign_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cvd.media import binaries

    tool = Path(__file__).resolve().parents[1] / "tools" / "setup_media_dependencies.py"
    folder = tmp_path / "mock"
    cache = tmp_path / "archives"
    cache.mkdir()
    monkeypatch.setattr(binaries, "directory", lambda: folder)
    setup = runpy.run_path(str(tool))
    archive = cache / FFMPEG.url.rsplit("/", 1)[1]
    archive.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="SHA-256"):
        setup["install"](FFMPEG, cache, False)
    assert not list(folder.iterdir()) and archive.read_bytes() == b"corrupt"
    other = folder / "ffmpeg.exe"
    other.write_bytes(b"existing")
    with pytest.raises(ValueError, match="Unrecognized"):
        setup["install"](FFMPEG, cache, False)
    assert other.read_bytes() == b"existing"


def test_publication_race_in_cli(tmp_path: Path, channel: Channel) -> None:
    events: list[Progress] = []
    target = tmp_path / "Тест.mp4"

    # Introduce the colliding file after the initial existence test.
    def send(obj: object) -> None:
        Channel.send(channel, obj)
        if isinstance(obj, tuple):
            target.write_bytes(b"owner")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(channel, "send", send)
        with pytest.raises(DownloadError) as err:
            engine.run(
                Request(URL, quality="best"), tmp_path, Console(Language.EN, False), events.append
            )
    assert err.value.reason == Reason.DUPLICATE and target.read_bytes() == b"owner"
    assert err.value.recovery and err.value.recovery.read_bytes() == b"ready"
    assert events[-1].update.stage == Stage.FAILED


def test_encoding_failure_or_stop_cleans_only_current_job(tmp_path: Path) -> None:
    other = tmp_path / ".cvd-other"
    other.mkdir()
    keep = other / "primary.bin"
    keep.write_bytes(b"user")
    with pytest.raises(KeyboardInterrupt), files.workspace(tmp_path) as root:
        (root / "primary.bin.part").write_bytes(b"partial")
        raise KeyboardInterrupt
    assert not root.exists() and keep.read_bytes() == b"user"


@pytest.mark.parametrize("answer", [False, True, None])
def test_late_decision(
    tmp_path: Path, channel: Channel, monkeypatch: pytest.MonkeyPatch, answer: bool | None
) -> None:
    target = tmp_path / "Тест.mp4"

    def send(obj: object) -> None:
        Channel.send(channel, obj)
        if isinstance(obj, tuple):
            target.write_bytes(b"owner")

    def decide(path: Path) -> bool:
        assert path == target
        if answer is None:
            raise DownloadError(Reason.CANCELLED)
        return answer

    monkeypatch.setattr(channel, "send", send)
    client = Console(Language.EN, False)
    monkeypatch.setattr(client, "copy", decide)
    events: list[Progress] = []
    request = Request(URL, quality="best")
    if answer:
        result = engine.run(request, tmp_path, client, events.append)
        assert (
            isinstance(result, Result)
            and result.path != target
            and result.path.read_bytes() == b"ready"
        )
    else:
        with pytest.raises(DownloadError) as err:
            engine.run(request, tmp_path, client, events.append)
        assert err.value.reason == Reason.CANCELLED
        assert err.value.recovery and err.value.recovery.read_bytes() == b"ready"
    assert target.read_bytes() == b"owner"


def test_shared_volume_reservations_release_even_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = shutil.disk_usage(tmp_path)._replace(free=6)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: usage)
    budget = files.SpaceBudget()
    other = tmp_path / "other"
    other.mkdir()
    with budget.reserve(tmp_path, 4) as adjust:
        with pytest.raises(DownloadError) as failed, budget.reserve(other, 4):
            pytest.fail("overcommitted one volume")
        assert failed.value.reason is Reason.SPACE
        adjust(1)
        with pytest.raises(RuntimeError), budget.reserve(other, 5):
            raise RuntimeError("interrupted job")
        adjust(6)
    with budget.reserve(other, 6):
        pass

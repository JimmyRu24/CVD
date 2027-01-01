"""A private process tree per operation, assigned before the worker gets a URL."""

import ctypes
import multiprocessing as mp
import os
import signal
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import (
    ExitStack,
    contextmanager,
    nullcontext,
    redirect_stderr,
    redirect_stdout,
    suppress,
)
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import BinaryIO, Protocol

from cvd.media import ffmpeg
from cvd.media.checkpoint import DRAFT, Control, LocalProgress, Work, identity
from cvd.media.diagnostics import classify, route_facts
from cvd.media.files import planned_space, require_space
from cvd.media.models import (
    DownloadError,
    Failure,
    Media,
    Plan,
    Point,
    Processing,
    Reason,
    Stage,
    Start,
    Update,
)
from cvd.media.routing import restrict_worker
from cvd.media.selection import positive
from cvd.media.source import Source, isolate
from cvd.network import Network


class Port(Protocol):
    def send(self, obj: object, /) -> None: ...
    def recv(self) -> object: ...
    def poll(self, timeout: float, /) -> bool: ...


def run_worker(port: Port) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if sys.platform != "win32":
        os.setsid()
    with Path(os.devnull).open("w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
        latest = Update(Stage.METADATA)
        source: Source | None = None
        primary: Failure | None = None
        stack = ExitStack()
        try:
            isolate()
            network = Network()
            url = port.recv()
            cached = None
            if isinstance(url, Start):
                network = url.network
                cached = url.cached
                url = url.url
                restrict_worker(network)
            if isinstance(url, tuple):
                url, cached = url
            if not isinstance(url, str):
                return

            def check() -> None:
                if port.poll(0) and port.recv() in ("pause", "save", "cancel"):
                    raise DownloadError(Reason.CANCELLED)

            if network.use_doh:
                from cvd.media.doh import install

                stack.enter_context(install(network, check))
            source = Source(port.send, network, check)
            with source.open(url, cached) as info:
                port.send(info)
                task = port.recv()
                if not isinstance(task, tuple):
                    return
                plan, output, *work = task

                def emit(update: Update) -> None:
                    nonlocal latest
                    latest = update
                    port.send(update)
                    check()

                source.emit = emit
                try:
                    transfer(source, plan, output, emit, *work)
                except Exception as exc:
                    fallback = {
                        Stage.ENCODE: Reason.ENCODE,
                        Stage.MERGE: Reason.MERGE,
                        Stage.VERIFY: Reason.INVALID,
                    }.get(
                        latest.stage, Reason.STREAM if isinstance(exc, OSError) else Reason.WORKER
                    )
                    primary = classify(exc, fallback)
                    raise
            port.send(Stage.VERIFY)
        except Exception as exc:
            detail = (
                primary
                or (source.metadata_failure if source else None)
                or classify(exc, Reason.WORKER)
            )
            if (
                source
                and source.network.address
                and detail.reason in (Reason.NETWORK, Reason.DNS)
                and detail.status is None
            ):
                detail = replace(detail, reason=Reason.PROXY)
            stage = latest.stage
            if source and stage not in (Stage.MERGE, Stage.ENCODE, Stage.VERIFY):
                stage = source.stage
            track = stage in (Stage.VIDEO, Stage.AUDIO)
            snapshot = latest if track and latest.stage == stage else Update(stage)
            port.send(
                replace(
                    route_facts(detail, network),
                    request_kind=detail.request_kind
                    or (
                        source.request_kind
                        if source and (track or stage == Stage.METADATA)
                        else None
                    ),
                    formats=detail.formats
                    if detail.formats is not None
                    else source.formats
                    if source
                    else None,
                    offset=detail.offset
                    if detail.offset is not None
                    else (snapshot.downloaded or 0)
                    if track
                    else 0,
                    stage=stage,
                    platform=source.platform if source else None,
                    transport=source.transport
                    if source and (track or stage == Stage.METADATA)
                    else None,
                    downloaded=snapshot.downloaded,
                    total=snapshot.total.bytes
                    if snapshot.total and not snapshot.total.approximate
                    else None,
                    speed=int(snapshot.speed) if snapshot.speed else None,
                )
            )
        finally:
            stack.close()


def copy_input(
    path: Path, output: Path, send: Callable[[Update], None], reserved: BinaryIO | None = None
) -> None:
    report = LocalProgress(send, copying=True, total=path.stat().st_size)
    with path.open("rb") as src, nullcontext(reserved) if reserved else output.open("xb") as dst:
        while block := src.read(1024 * 1024):
            if dst.write(block) != len(block):
                raise DownloadError(Reason.SPACE)
            report(dst.tell())
        dst.flush()


def transfer(
    source: Source,
    plan: Plan,
    output: Path,
    send: Callable[[Update], None],
    work: Work | None = None,
) -> None:
    expected = positive(source.raw.get("duration"))
    if source.raw.get("duration_approx") or source.raw.get("duration_is_estimate"):
        expected = None
    elif work and work.media.direct:
        expected = work.media.duration
    inputs = [output.parent / "primary.bin"]
    stage = Stage.AUDIO if plan.audio_only else Stage.VIDEO

    # The origin may reveal exact sizes only in its first HTTP response.
    def primary_space(total: int, start: int) -> int:
        sound = plan.quality.sound
        extra = sound.size.bytes if sound and sound.size else 0
        return planned_space(plan, expected, start, known=total + extra)

    source.download(plan.quality.primary, stage, inputs[0], work, budget=primary_space)
    received = inputs[0].stat().st_size
    if plan.quality.sound:
        inputs.append(output.parent / "sound.bin")
        first = received

        def sound_space(total: int, start: int) -> int:
            return planned_space(plan, expected, first + start, known=first + total)

        send(Update(Stage.AUDIO))
        source.download(plan.quality.sound, Stage.AUDIO, inputs[-1], work, budget=sound_space)
        received += inputs[-1].stat().st_size
    require_space(output.parent, planned_space(plan, expected, received, known=received))
    with ExitStack() as guard:
        draft = None
        reserved = None
        if work:
            if work.root(output.parent.parent) != output.parent or not DRAFT.fullmatch(output.name):
                raise DownloadError(Reason.RESUME)
            # Exclusive create. Keep the handle open across the entire Windows encode.
            reserved = guard.enter_context(output.open("xb"))
            stat = os.fstat(reserved.fileno())
            draft = Point(output.name, stat.st_dev, stat.st_ino, 0, "", 0)
            if identity(output) != (draft.device, draft.inode):
                raise DownloadError(Reason.RESUME)
            send(Update(Stage.ENCODE if plan.transcode else Stage.MERGE, draft=draft))
        if (
            work
            and work.media.direct
            and not plan.audio_only
            and not plan.transcode
            and not plan.quality.sound
            and plan.extension == "mp4"
            and plan.quality.primary.container == "mp4"
        ):
            copy_input(inputs[0], output, send, reserved)
            send(Update(Stage.VERIFY, processing=Processing("verify")))
            facts = ffmpeg.verify(plan, output, expected)
        else:
            facts = ffmpeg.process(plan, inputs, output, send, expected, draft)
        send(Update(Stage.VERIFY, facts=facts))


if sys.platform == "win32":
    from ctypes import wintypes as win

    class _Limits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_int64),
            ("job_time", ctypes.c_int64),
            ("flags", win.DWORD),
            ("minimum", ctypes.c_size_t),
            ("maximum", ctypes.c_size_t),
            ("active", win.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority", win.DWORD),
            ("scheduling", win.DWORD),
        ]

    class _Extended(ctypes.Structure):
        _fields_ = [
            ("basic", _Limits),
            ("io", ctypes.c_uint64 * 6),
            ("memory", ctypes.c_size_t * 4),
        ]

    class _Accounting(ctypes.Structure):
        _fields_ = [
            ("times", ctypes.c_int64 * 4),
            ("page_faults", win.DWORD),
            ("total", win.DWORD),
            ("active", win.DWORD),
            ("terminated", win.DWORD),
        ]

    def assign(process_handle: int) -> Callable[[], None]:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateJobObjectW
        create.argtypes = [ctypes.c_void_p, win.LPCWSTR]
        create.restype = win.HANDLE
        handle = create(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        job = win.HANDLE(handle)

        def close() -> None:
            # The wrapper may exit before FFmpeg has released its output handle.
            try:
                if kernel.TerminateJobObject(job, 1):
                    deadline = time.monotonic() + 2
                    info = _Accounting()
                    while time.monotonic() < deadline and kernel.QueryInformationJobObject(
                        job, 1, ctypes.byref(info), ctypes.sizeof(info), None
                    ):
                        if not info.active:
                            break
                        time.sleep(0.015)
            finally:
                kernel.CloseHandle(job)

        limits = _Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(
            job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ) or not kernel.AssignProcessToJobObject(job, win.HANDLE(process_handle)):
            code = ctypes.get_last_error()
            close()
            raise ctypes.WinError(code)
        return close


@contextmanager
def worker(target: Callable[[Port], None] = run_worker) -> Iterator[Port]:
    context = mp.get_context("spawn")
    parent, child = context.Pipe()
    proc = context.Process(target=target, args=(child,), name="cvd-media")
    close: Callable[[], None] | None = None
    with parent, child:
        try:
            proc.start()
            child.close()
            if sys.platform == "win32":
                try:
                    close = assign(proc.sentinel)
                except OSError as exc:
                    raise DownloadError(Reason.WORKER) from exc
            yield parent
        finally:
            if close is not None:
                close()
            if proc.pid is not None:
                if sys.platform != "win32":
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                proc.join(1)
                if proc.is_alive():
                    proc.kill()
                    proc.join(3)
            proc.close()


def receive(
    port: Port, stop: Event, emit: Callable[[Update], None], timeout: float = 90
) -> Media | Stage:
    last = time.monotonic()
    deadline = None
    while True:
        if stop.is_set():
            if not isinstance(stop, Control) or not stop.work:
                raise DownloadError(Reason.CANCELLED)
            if deadline is None:
                # A blocked socket may never reach the next cooperative boundary.
                deadline = time.monotonic() + 0.3
                with suppress(OSError):
                    port.send("pause" if stop.pausing else "save" if stop.saving else "cancel")
            elif time.monotonic() >= deadline:
                raise DownloadError(Reason.CANCELLED)
        if time.monotonic() - last > timeout:
            raise DownloadError(Reason.TIMEOUT)
        try:
            if not port.poll(0.1):
                continue
            message = port.recv()
        except (EOFError, OSError) as exc:
            raise DownloadError(Reason.WORKER) from exc
        last = time.monotonic()
        if isinstance(message, Failure):
            raise DownloadError(message.reason, detail=message)
        if isinstance(message, Reason):
            raise DownloadError(message)
        if isinstance(message, Update):
            emit(message)
        elif isinstance(message, (Media, Stage)):
            return message
        else:
            raise DownloadError(Reason.WORKER)

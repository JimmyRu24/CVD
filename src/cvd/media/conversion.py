"""One cancellable local conversion, independent of the download queue."""

import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from enum import StrEnum, auto
from pathlib import Path
from threading import Event
from uuid import uuid4

from cvd.domain import Job, JobKind, JobState
from cvd.history import published
from cvd.media import ffmpeg, files
from cvd.media.binaries import FFMPEG, installed
from cvd.media.checkpoint import LocalProgress, check_folder, identity, receipt, validate_part
from cvd.media.conversion_plan import Operation, Recipe, arguments, verify
from cvd.media.local import Source, capabilities, fingerprint, inspect, local_path
from cvd.media.models import (
    DownloadError,
    Facts,
    Failure,
    Processing,
    Reason,
    Result,
    Stage,
    Update,
)
from cvd.media.process import Port, worker
from cvd.media.recovery import Publication
from cvd.media.source import isolate


class Decision(StrEnum):
    DUPLICATE = auto()
    LARGER = auto()


@dataclass(frozen=True, slots=True)
class Tick:
    stage: Stage
    seconds: float = 0
    eta: float | None = None
    processing: Processing | None = None


def child(port: Port) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    isolate()
    stage = Stage.ANALYSIS
    try:
        request = port.recv()
        if not installed(FFMPEG):
            raise DownloadError(Reason.FFMPEG)
        if isinstance(request, str):
            clip = inspect(local_path(request))
            port.send(Source(clip, capabilities("-encoders"), capabilities("-muxers")))
        elif isinstance(request, tuple):
            recipe, output = request
            if fingerprint(recipe.source.path) != recipe.source.stamp:
                raise DownloadError(Reason.INVALID)
            stage = Stage.ENCODE

            def report(data: Processing) -> None:
                port.send(Tick(stage, data.seconds or 0, data.eta, data))

            c = recipe.source
            w, h = recipe.dimensions or (c.width, c.height)
            total = c.duration if recipe.video else recipe.sounds[0].track.duration or c.duration
            coding = recipe.encoder not in ("", "copy")
            operation = "video" if coding else "audio" if recipe.recode else "remux"
            ffmpeg.execute(
                lambda path, backend: arguments(recipe, path, backend),
                output,
                report,
                operation,
                total or None,
                recipe.preference if recipe.encoder == "libx264" else None,
                c.color.hardware(w, h),
                recipe.device_dir,
            )
            stage = Stage.VERIFY
            report(Processing("verify"))
            clip = inspect(output)
            verify(recipe, clip)
            sound = clip.audio[0] if clip.audio else None
            port.send(
                Facts(
                    clip.width or None,
                    clip.height or None,
                    float(clip.fps) if clip.fps and not clip.variable else None,
                    round(sound.bitrate / 1000) or None if sound else None,
                    clip.video,
                    sound.codec if sound else "",
                )
            )
    except DownloadError as exc:
        port.send(exc.detail or Failure(exc.reason, stage=stage))
    except subprocess.TimeoutExpired:
        port.send(Failure(Reason.TIMEOUT, stage=stage))
    except OSError as exc:
        port.send(files.file_failure(exc, Reason.INVALID, stage).detail)
    except Exception:
        port.send(Failure(Reason.WORKER, stage=stage))


def check(stop: Event) -> None:
    if stop.is_set():
        raise DownloadError(Reason.CANCELLED)


def run_task(
    request: str | tuple[Recipe, Path], stop: Event, emit: Callable[[Tick], None]
) -> Source | Facts:
    check(stop)
    try:
        with worker(child) as port:
            port.send(request)
            last = time.monotonic()
            while True:
                check(stop)
                if time.monotonic() - last > 120:
                    raise DownloadError(Reason.TIMEOUT)
                if not port.poll(0.08):
                    continue
                message = port.recv()
                last = time.monotonic()
                if isinstance(message, Tick):
                    emit(message)
                elif isinstance(message, Failure):
                    raise DownloadError(message.reason, detail=message)
                elif isinstance(message, Reason):
                    raise DownloadError(message)
                elif isinstance(message, (Source, Facts)):
                    return message
                else:
                    raise DownloadError(Reason.WORKER)
    except (OSError, EOFError) as exc:
        raise DownloadError(Reason.WORKER) from exc


def analyze(value: str, stop: Event) -> Source:
    source = run_task(value, stop, lambda _: None)
    if not isinstance(source, Source):
        raise DownloadError(Reason.INVALID)
    return source


def estimate_output(recipe: Recipe) -> int:
    source = recipe.source
    if recipe.bitrate:
        size = round(recipe.bitrate * 125 * source.duration)
    elif not recipe.video:
        size = 0
        for sound in recipe.sounds:
            if sound.codec == "pcm_s16le":
                size += round(source.duration * sound.channels * sound.rate * 2)
            else:
                rate = sound.track.bitrate if sound.encoder == "copy" else 0
                size += round(source.duration * (rate or 256000) / 8)
    else:
        size = round(source.size * (1.25 if recipe.recode else 1))
    return size + max(1024**2, size // 50)


def convert(
    recipe: Recipe,
    folder: Path,
    job: Job,
    stop: Event,
    emit: Callable[[Tick], None],
    ask: Callable[[Decision, Path, int], bool],
    *,
    space: files.SpaceBudget | None = None,
) -> Result:
    if job.kind != JobKind.CONVERSION:
        raise ValueError("Expected conversion job")
    check(stop)
    source = recipe.source
    try:
        parent = check_folder(folder)
        target = folder / recipe.filename
        copy = files.occupied(target)
        if copy and not ask(Decision.DUPLICATE, target, 0):
            raise DownloadError(Reason.CANCELLED)
        check(stop)
        root = Path(tempfile.mkdtemp(prefix=".cvd-", dir=folder))
        token = identity(root, directory=True)
        output = root / f"ready-{uuid4().hex}.{recipe.ext}"
        preserve = False
        owner: tuple[int, int] | None = None

        def validate_root() -> None:
            if check_folder(folder) != parent or identity(root, directory=True) != token:
                raise DownloadError(Reason.FOLDER)

        try:

            def update(tick: Tick) -> None:
                nonlocal owner
                if owner is None and output.exists():
                    owner = identity(output)
                if owner is not None:
                    adjust(max(0, estimate - output.stat().st_size))
                emit(tick)

            estimate = estimate_output(recipe)
            with (space or files.SpaceBudget()).reserve(folder, estimate) as adjust:
                preference = recipe.preference if recipe.encoder == "libx264" else None
                with ffmpeg.scratch(output, preference) as device_dir:
                    facts = run_task((replace(recipe, device_dir=device_dir), output), stop, update)
            if not isinstance(facts, Facts):
                raise DownloadError(Reason.INVALID)
            check(stop)
            validate_root()
            if owner is not None and owner != identity(output):
                raise DownloadError(Reason.INVALID)

            def hash_status(message: Update) -> None:
                emit(Tick(Stage.VERIFY, processing=message.processing))

            status = LocalProgress(hash_status, total=output.stat().st_size)

            def on_bytes(count: int) -> None:
                check(stop)
                status(count)

            verified = receipt(output, on_bytes)
            if (
                recipe.operation == Operation.COMPRESS
                and verified.offset >= source.size
                and not ask(Decision.LARGER, target, verified.offset)
            ):
                raise DownloadError(Reason.CANCELLED)
            check(stop)

            checked = False

            publication = Publication(output, verified, job, facts, recipe.operation.value)

            def before(candidate: Path) -> None:
                nonlocal checked
                check(stop)
                validate_root()
                if not checked:
                    validate_part(output, verified, lambda: check(stop))
                    checked = True
                elif identity(output) != (verified.device, verified.inode):
                    raise DownloadError(Reason.INVALID)
                if candidate != target:
                    publication.record(candidate)
                check(stop)

            try:
                publication.record(target)
                try:
                    path = files.publish(output, target, copy, before=before)
                except DownloadError as exc:
                    if exc.reason != Reason.DUPLICATE or copy:
                        raise
                    if not ask(Decision.DUPLICATE, target, verified.offset):
                        raise DownloadError(Reason.CANCELLED) from exc
                    checked = False
                    path = files.publish(output, target, True, before=before)
            except (OSError, DownloadError) as exc:
                cause = exc.reason if isinstance(exc, DownloadError) else files.file_error(exc)
                if cause == Reason.CANCELLED:
                    publication.finish()
                    raise
                preserve = True
                if isinstance(exc, OSError):
                    raise files.file_failure(exc, Reason.PUBLISH, Stage.PUBLISH, output) from exc
                raise DownloadError(
                    cause, output, detail=exc.detail or Failure(cause, stage=Stage.PUBLISH)
                ) from exc
            result = Result(path, verified.offset, replace(job, state=JobState.COMPLETED))
            event = published(
                result, facts, operation=recipe.operation.value, digest=verified.digest
            )
            publication.finish()
            return event
        finally:
            if not preserve:
                with suppress(DownloadError, OSError):
                    validate_root()
                    if output.exists():
                        original_id = owner or identity(output)
                        for _ in range(20):
                            validate_root()
                            if identity(output) != original_id:
                                break
                            try:
                                output.unlink()
                                break
                            except PermissionError:
                                time.sleep(0.025)
                    root.rmdir()
    except OSError as exc:
        raise files.file_failure(exc, Reason.FOLDER, Stage.PREPARE) from exc

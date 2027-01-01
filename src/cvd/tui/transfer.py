"""One worker-side Decisions adapter. Only the event loop touches widgets."""

import asyncio
import hashlib
import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum, auto
from pathlib import Path
from threading import Event, Lock
from uuid import uuid4

from cvd.domain import Job, JobKind, JobState
from cvd.history import published
from cvd.media import engine
from cvd.media.checkpoint import Control, validate_part
from cvd.media.files import occupied, publish
from cvd.media.models import (
    DownloadError,
    Facts,
    Media,
    Plan,
    Progress,
    Quality,
    Reason,
    Request,
    Result,
    Stage,
    Update,
)
from cvd.media.selection import RATES
from cvd.windows import FileStamp, stamp


class View(StrEnum):
    ADMIT = auto()
    QUEUED = auto()
    REVIEW = auto()
    ENTRY = auto()
    PAUSING = auto()
    PAUSED = auto()
    HELD = auto()
    RESTART = auto()
    WORK = auto()
    VIDEO = auto()
    AUDIO = auto()
    TRANSCODE = auto()
    SILENT = auto()
    COPY = auto()
    DELETE = auto()
    CONFIRM = auto()
    STOPPING = auto()
    DONE = auto()
    FAILED = auto()
    CANCELLED = auto()


ACTIVE = frozenset({Stage.VIDEO, Stage.AUDIO, Stage.MERGE, Stage.ENCODE, Stage.VERIFY})


@dataclass(slots=True)
class Question:
    view: View
    name: str = ""
    ready: Event = field(default_factory=Event)
    index: int = 0
    deferred: bool = False
    storage_failed: bool = False


class Deferred(Exception):
    """Unwind the analysis context before waiting in FIFO."""


def stream_key(quality: Quality) -> str:
    """Compare selected tracks after extraction without storing expiring URLs."""
    fields = [
        (s.format_id, s.container, s.video, s.audio, s.width, s.height, s.fps)
        for s in (quality.primary, quality.sound)
        if s
    ]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Intent:
    resolution: int | None
    fps: float | None
    rate: int | None
    extension: str
    encode_video: bool
    encode_audio: bool
    sound: bool
    format_key: str = ""
    bitrate: float = 0

    def matches(self, quality: Quality) -> bool:
        return (not self.format_key or self.format_key == stream_key(quality)) and (
            not self.bitrate
            or not quality.primary.bitrate
            or abs(quality.primary.bitrate / self.bitrate - 1) <= 0.05
        )

    def label(self, unit: str) -> str:
        parts = [self.extension.upper()]
        if self.resolution:
            parts.append(f"{self.resolution}p")
        if self.fps:
            parts.append(f"{self.fps:g} FPS")
        if self.rate:
            parts.append(f"{self.rate} {unit}")
        return " · ".join(parts)

    @classmethod
    def from_plan(cls, plan: Plan) -> "Intent":
        video = None if plan.audio_only else plan.quality.primary
        return cls(
            video.resolution if video else None,
            video.fps if video else None,
            plan.mp3_rate,
            plan.extension,
            plan.encode_video,
            plan.encode_audio,
            bool(plan.quality.audio_codec),
            stream_key(plan.quality),
            plan.quality.primary.bitrate,
        )


class Transfer:
    def __init__(
        self,
        request: Request,
        folder: Path | None,
        deliver: Callable[["Transfer", Question | Update], None],
        *,
        job: Job | None = None,
        intent: Intent | None = None,
        copy_name: str = "",
    ) -> None:
        self.attempt = uuid4()
        self.intent = intent
        self.copy_name = copy_name
        self.conflict = ""
        self.request = request
        self.folder = folder
        self.job = job or Job(JobKind.AUDIO_DOWNLOAD if request.audio else JobKind.VIDEO_DOWNLOAD)
        self.stop = Control()
        self.loop = asyncio.get_running_loop()
        self.deliver = deliver
        self.media: Media | None = None
        self.choices: tuple[Quality, ...] = ()
        self.choice: Quality | None = None
        self.plan: Plan | None = None
        self.ready_file: Result | None = None
        self.identity: FileStamp | None = None
        self.stage: Stage | None = None
        self.latest: Update | None = None
        self.lock = Lock()

    def ask(self, view: View, name: str = "") -> int:
        prompt = Question(view, name)
        self.loop.call_soon_threadsafe(self.deliver, self, prompt)
        while not self.stop.is_set():
            if prompt.ready.wait(0.05) and not self.stop.is_set():
                if prompt.storage_failed:
                    raise DownloadError(Reason.STORAGE)
                if prompt.deferred:
                    raise Deferred
                return prompt.index
        raise DownloadError(Reason.CANCELLED)

    def video(self, media: Media, choices: tuple[Quality, ...], unavailable: bool) -> Quality:
        self.media = media
        self.choices = choices
        if self.intent:
            for quality in choices:
                if (quality.primary.resolution, quality.primary.fps) == (
                    self.intent.resolution,
                    self.intent.fps,
                ) and self.intent.matches(quality):
                    self.choice = quality
                    return quality
            raise DownloadError(Reason.QUALITY)
        index = self.ask(View.VIDEO)
        self.choice = choices[max(0, index - 1)]
        return self.choice

    def audio(self, media: Media) -> int | None:
        self.media = media
        if self.intent:
            return self.intent.rate
        return (*RATES, None)[self.ask(View.AUDIO)]

    def transcode(self) -> bool:
        if self.intent:
            return self.intent.encode_video or self.intent.encode_audio
        return self.ask(View.TRANSCODE) == 0

    def selected(self, media: Media, plan: Plan) -> None:
        self.media = media
        self.plan = plan
        actual = Intent.from_plan(plan)
        if self.intent:
            if (
                not self.intent.matches(plan.quality)
                or replace(actual, format_key=self.intent.format_key, bitrate=self.intent.bitrate)
                != self.intent
            ):
                raise DownloadError(Reason.QUALITY)
            return
        if not plan.audio_only and not plan.quality.audio_codec:
            self.ask(View.SILENT)
        self.intent = actual
        self.ask(View.ADMIT)

    def copy(self, target: Path) -> bool:
        if self.copy_name == target.name:
            return True
        self.conflict = target.name
        # The engine attaches the verified path if publication lost a race.
        raise DownloadError(Reason.DUPLICATE)

    def progress(self, event: Progress) -> None:
        if self.stop.is_set() or event.job.id != self.job.id:
            return
        update = event.update
        with self.lock:
            if update.stage == self.stage:
                self.latest = update
                return
            self.stage = update.stage
            self.latest = None
        self.loop.call_soon_threadsafe(self.deliver, self, update)

    def take(self) -> Update | None:
        with self.lock:
            value, self.latest = self.latest, None
            return value

    def publish_copy(self, ready: Result, identity: FileStamp | None) -> Result:
        if (
            not self.folder
            or not self.copy_name
            or Path(self.copy_name).name != self.copy_name
            or Path(self.copy_name).suffix != ready.path.suffix
            or not ready.path.parent.name.startswith(".cvd-")
            or ready.path.parent.parent != self.folder
            or not identity
            or stamp(ready) != identity
        ):
            raise DownloadError(Reason.PUBLISH, ready.path)
        if self.stop.is_set():
            raise DownloadError(Reason.CANCELLED, ready.path)
        if self.stop.work:
            work = self.stop.work
            if not work.ready or work.root(self.folder) / work.ready.name != ready.path:
                raise DownloadError(Reason.PUBLISH, ready.path)
            validate_part(ready.path, work.ready)
            target = self.folder / self.copy_name
            path = publish(ready.path, target, occupied(target), before=self.stop.before_publish)
            self.stop.work.cleanup(self.folder)
        else:
            path = publish(ready.path, self.folder / self.copy_name, True)
        with suppress(OSError):
            ready.path.parent.rmdir()
        result = Result(path, ready.size, replace(self.job, state=JobState.COMPLETED))
        self.identity = stamp(result)
        saved = self.stop.work
        return published(
            result,
            (saved.facts if saved else None) or Facts(),
            media=saved.media if saved else None,
            digest=saved.ready.digest if saved and saved.ready else "",
        )

    def run(self) -> Result:
        try:
            result = engine.run(
                self.request, self.folder, self, self.progress, self.stop, job=self.job
            )
        except DownloadError as exc:
            if exc.recovery and (self.conflict or exc.reason == Reason.STORAGE):
                try:
                    self.ready_file = Result(exc.recovery, exc.recovery.stat().st_size, self.job)
                    self.identity = stamp(self.ready_file)
                except OSError:
                    raise DownloadError(Reason.PUBLISH, exc.recovery) from exc
            raise
        if not isinstance(result, Result) or result.job.id != self.job.id:
            raise DownloadError(Reason.WORKER)
        if self.folder and result.path.parent == self.folder:
            self.identity = stamp(result)
        return result

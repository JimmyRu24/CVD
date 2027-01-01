"""Durable per-stream boundaries. Only the engine thread commits worker receipts."""

import hashlib
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, BinaryIO
from uuid import uuid4

from cvd.media.models import (
    DownloadError,
    Facts,
    Media,
    Plan,
    Point,
    Processing,
    Reason,
    Stage,
    Stream,
    Update,
)

if TYPE_CHECKING:
    from cvd.media.files import SpaceBudget

DRAFT = re.compile(r"ready-[0-9a-f]{32}\.[a-z0-9]{2,5}")
INPUTS = ("primary.bin", "sound.bin")


def identity(path: Path, *, directory: bool = False) -> tuple[int, int]:
    info = path.lstat()
    if (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        or (not directory and info.st_nlink != 1)
    ):
        raise DownloadError(Reason.RESUME)
    return info.st_dev, info.st_ino


class FolderLink(DownloadError):
    def __init__(self) -> None:
        super().__init__(Reason.FOLDER)


def check_folder(path: Path) -> tuple[int, int]:
    try:
        if not path.is_absolute():
            raise DownloadError(Reason.FOLDER)
        for parent in path.parents:
            identity(parent, directory=True)
        return identity(path, directory=True)
    except DownloadError as exc:
        if exc.reason == Reason.FOLDER:
            raise
        raise FolderLink from exc
    except OSError as exc:
        raise DownloadError(Reason.FOLDER) from exc


class LocalProgress:
    """Only real disk progress renews the worker watchdog."""

    def __init__(
        self, send: Callable[[Update], None], *, copying: bool = False, total: int | None = None
    ) -> None:
        self.send = send
        self.copying = copying
        self.total = total
        self.start = self.last = time.monotonic()
        self.report(0, 0)

    def report(self, offset: int, elapsed: float) -> None:
        data = Processing(
            "copy" if self.copying else "hash",
            offset,
            self.total,
            offset / elapsed if elapsed > 0 and offset else None,
            elapsed,
            byte_units=True,
        )
        self.send(Update(Stage.VERIFY, local_bytes=offset, copying=self.copying, processing=data))

    def __call__(self, offset: int) -> None:
        now = time.monotonic()
        if now - self.last >= 0.4 or offset == self.total:
            self.report(offset, now - self.start)
            self.last = now


def receipt(path: Path, progress: Callable[[int], None] | None = None) -> Point:
    device, inode = identity(path)
    with path.open("rb") as f:
        before = os.fstat(f.fileno())
        digest = hashlib.sha256()
        while block := f.read(1024 * 1024):
            digest.update(block)
            if progress:
                progress(f.tell())
        after = os.fstat(f.fileno())
        if (
            (before.st_dev, before.st_ino) != (device, inode)
            or before.st_size != f.tell()
            or after.st_size != before.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or identity(path) != (device, inode)
        ):
            raise DownloadError(Reason.INVALID)
    return Point(
        path.name, device, inode, after.st_size, digest.hexdigest(), after.st_size, complete=True
    )


def check_identity(path: Path, part: Point) -> None:
    try:
        if identity(path) != (part.device, part.inode):
            raise DownloadError(Reason.RESUME)
        size = path.stat().st_size
        if (
            not 0 < part.offset <= size
            or part.offset > part.total
            or (part.complete and size != part.total)
        ):
            raise DownloadError(Reason.RESUME)
    except OSError as exc:
        raise DownloadError(Reason.RESUME) from exc


def read_prefix(
    stream: BinaryIO,
    part: Point,
    update: Callable[[bytes], None],
    check: Callable[[], None],
    progress: Callable[[int], None] | None = None,
) -> None:
    before = os.fstat(stream.fileno())
    if (before.st_dev, before.st_ino) != (part.device, part.inode) or before.st_nlink != 1:
        raise DownloadError(Reason.RESUME)
    left = part.offset
    while left:
        check()
        block = stream.read(min(left, 1024 * 1024))
        if not block:
            raise DownloadError(Reason.RESUME)
        update(block)
        left -= len(block)
        if progress:
            progress(part.offset - left)
    after = os.fstat(stream.fileno())
    if (
        after.st_mtime_ns != before.st_mtime_ns
        or after.st_size != before.st_size
        or after.st_nlink != 1
    ):
        raise DownloadError(Reason.RESUME)


def validate_part(path: Path, part: Point, check: Callable[[], None] = lambda: None) -> None:
    check_identity(path, part)
    try:
        with path.open("rb") as stream:
            digest = hashlib.sha256()
            read_prefix(stream, part, digest.update, check)
            if digest.hexdigest() != part.digest:
                raise DownloadError(Reason.RESUME)
    except OSError as exc:
        raise DownloadError(Reason.RESUME) from exc


def selected_media(media: Media, plan: Plan) -> Media:
    streams: tuple[Stream, ...] = (plan.quality.primary,)
    if plan.quality.sound:
        streams += (plan.quality.sound,)
    return replace(
        media,
        author=None,
        streams=tuple(
            replace(s, index=i, size=None, bitrate=0, preference=0, delivery="")
            for i, s in enumerate(streams)
        ),
    )


@dataclass(frozen=True, slots=True)
class Work:
    name: str
    parent: tuple[int, int]
    directory: tuple[int, int]
    media: Media
    target: str
    points: tuple[Point, ...] = ()
    ready: Point | None = None
    publishing: str = ""
    copying: bool = False
    facts: Facts | None = None
    publication: int = 0
    route: str = ""
    sound_bytes: int | None = None
    draft: Point | None = None
    request_hash: str = ""
    resource_hash: str = ""

    @classmethod
    def load(cls, raw: dict[str, Any]) -> "Work":
        data = dict(raw)
        media = dict(data["media"])
        media["streams"] = tuple(Stream(**s) for s in media["streams"])
        data["media"] = Media(**media)
        data["parent"] = tuple(data["parent"])
        data["directory"] = tuple(data["directory"])
        data["points"] = tuple(Point(**p) for p in data["points"])
        if data.get("facts"):
            data["facts"] = Facts(**data["facts"])
        if data["ready"]:
            data["ready"] = Point(**data["ready"])
        if data.get("draft"):
            draft = Point(**data["draft"])
            if not DRAFT.fullmatch(draft.name) or draft.complete or data["ready"]:
                raise ValueError
            data["draft"] = draft
        work = cls(**data)
        for name in (work.target, work.publishing, work.ready.name if work.ready else ""):
            if name and (Path(name).name != name or ":" in name or name in (".", "..")):
                raise ValueError
        if not re.fullmatch(r"\.cvd-[a-z0-9_]+", work.name):
            raise ValueError
        if work.ready and (not work.ready.complete or work.ready.offset != work.ready.total):
            raise ValueError
        if tuple(p.name for p in work.points) != INPUTS[: len(work.points)]:
            raise ValueError
        return work

    def root(self, folder: Path) -> Path:
        if check_folder(folder) != self.parent:
            raise DownloadError(Reason.FOLDER)
        root = folder / self.name
        try:
            if (
                not re.fullmatch(r"\.cvd-[a-z0-9_]+", self.name)
                or identity(root, directory=True) != self.directory
            ):
                raise DownloadError(Reason.RESUME)
        except OSError as exc:
            raise DownloadError(Reason.RESUME) from exc
        return root

    def matches_track(self, name: str, stream: Stream) -> bool:
        index = INPUTS.index(name)
        return index < len(self.media.streams) and self.media.streams[index] == replace(
            stream, index=index, size=None, bitrate=0, preference=0, delivery=""
        )

    def point(self, name: str) -> Point | None:
        return next((p for p in self.points if p.name == name), None)

    @property
    def complete(self) -> bool:
        return len(self.points) == len(self.media.streams) and all(p.complete for p in self.points)

    @property
    def can_resume(self) -> bool:
        return bool(self.points and all(p.complete for p in self.points)) or bool(
            self.points
            and self.points[-1].offset
            and self.points[-1].etag
            and not self.points[-1].complete
        )

    @property
    def has_video(self) -> bool:
        return bool(
            not self.ready
            and len(self.media.streams) == 2
            and self.points
            and self.points[0].name == INPUTS[0]
            and self.points[0].complete
            and not self.complete
        )

    def check_video(self, folder: Path) -> None:
        if not self.has_video:
            raise DownloadError(Reason.RESUME)
        validate_part(self.root(folder) / INPUTS[0], self.points[0])

    def check(
        self, folder: Path, *, defer_prefix: bool = False, cancel: Callable[[], None] = lambda: None
    ) -> None:
        root = self.root(folder)
        for p in self.points:
            if p.name not in INPUTS or (p.complete and p.offset != p.total):
                raise DownloadError(Reason.RESUME)
            if defer_prefix and not p.complete:
                check_identity(root / p.name, p)
            else:
                validate_part(root / p.name, p, cancel)
        if self.points and self.points[-1].complete and not self.complete:
            remaining = root / INPUTS[1]
            if remaining.exists() or remaining.is_symlink():
                raise DownloadError(Reason.RESUME)
        if not self.can_resume:
            raise DownloadError(Reason.RESUME)

    def published(self, folder: Path) -> bool:
        if not self.ready or not self.publishing:
            return False
        if check_folder(folder) != self.parent:
            raise DownloadError(Reason.FOLDER)
        target = folder / self.publishing
        if target.parent != folder:
            raise DownloadError(Reason.RESUME)
        try:
            validate_part(target, self.ready)
            return True
        except DownloadError:
            return False

    def discard_draft(self, folder: Path) -> None:
        draft = self.draft
        if not draft or self.ready or draft.complete or not DRAFT.fullmatch(draft.name):
            return
        with suppress(DownloadError, OSError):
            for _ in range(20):
                path = self.root(folder) / draft.name
                if identity(path) != (draft.device, draft.inode):
                    return
                try:
                    path.unlink()
                    return
                except PermissionError:
                    time.sleep(0.025)

    def cleanup(self, folder: Path) -> None:
        self.discard_draft(folder)
        # Never recursively remove a recovered directory or remove the verified output.
        with suppress(DownloadError, OSError):
            root = self.root(folder)
            for p in self.points:
                if p.name in INPUTS:
                    path = root / p.name
                    with suppress(OSError, DownloadError):
                        if p.offset:
                            validate_part(path, p)
                        if identity(path) == (p.device, p.inode):
                            path.unlink()
            root.rmdir()


class Control(Event):
    def __init__(self) -> None:
        super().__init__()
        self.work: Work | None = None
        self.space: SpaceBudget | None = None
        self.commit: Callable[[Work | None], None] | None = None
        self.pausing = False
        self.saving = False
        self.retry = False
        self.restart_sound = False
        self.route = ""
        self.request_hash = ""
        self.resource_hash = ""

    def save(self, work: Work | None) -> None:
        if self.commit:
            try:
                self.commit(work)
            except DownloadError:
                if work and (work.ready or work.draft):
                    self.work = work
                raise
        self.work = work

    def record(self, update: Update) -> None:
        work = self.work
        if work and update.draft:
            self.save(replace(work, draft=update.draft))
        if work and update.point:
            points = tuple(p for p in work.points if p.name != update.point.name)
            self.save(replace(work, points=(*points, update.point)))

    def prepare(self, folder: Path, media: Media, plan: Plan, target: Path, copy: bool) -> Path:
        selected = selected_media(media, plan)
        if self.work:
            root = self.work.root(folder)
            prior = self.work.media
            if prior.direct != selected.direct or (
                prior.direct
                and self.work.resource_hash
                and self.work.resource_hash != self.resource_hash
            ):
                raise DownloadError(Reason.RESUME)
            if (prior.identifier, prior.source, prior.streams) != (
                selected.identifier,
                selected.source,
                selected.streams,
            ):
                raise DownloadError(Reason.RESUME)
            if (prior.duration is not None and prior.duration != selected.duration) or (
                self.work.points and self.work.target.rpartition(".")[2] != plan.extension
            ):
                raise DownloadError(Reason.RESUME)
            for name, track in zip(INPUTS, (plan.quality.primary, plan.quality.sound), strict=True):
                part = self.work.point(name)
                if (
                    part
                    and track
                    and track.size
                    and not track.size.approximate
                    and part.total
                    and part.total != track.size.bytes
                    and not (self.restart_sound and name == INPUTS[1])
                ):
                    raise DownloadError(Reason.RESUME)
            if self.work.draft:
                self.work.discard_draft(folder)
                self.save(replace(self.work, draft=None))
            if self.restart_sound:
                self.work.check_video(folder)
                if (
                    not prior.identifier
                    or not prior.source
                    or not plan.quality.sound
                    or (prior.duration is not None and prior.duration != selected.duration)
                ):
                    raise DownloadError(Reason.RESUME)
                sound = root / INPUTS[1]
                old = self.work.point(INPUTS[1])
                if sound.exists() or sound.is_symlink():
                    if not old or old.complete or identity(sound) != (old.device, old.inode):
                        raise DownloadError(Reason.RESUME)
                    if old.offset:
                        validate_part(sound, old)
                    if self.is_set():
                        raise DownloadError(Reason.CANCELLED)
                    # Explicitly confirmed discard. The complete video stays in place.
                    sound.unlink()
                self.save(replace(self.work, points=self.work.points[:1], route=self.route))
        else:
            parent = check_folder(folder)
            root = Path(tempfile.mkdtemp(prefix=".cvd-", dir=folder))
            self.save(
                Work(
                    root.name,
                    parent,
                    identity(root, directory=True),
                    selected,
                    target.name,
                    copying=copy,
                    request_hash=self.request_hash,
                    resource_hash=self.resource_hash if selected.direct else "",
                    route=self.route,
                    sound_bytes=plan.quality.sound.size.bytes
                    if plan.quality.sound
                    and plan.quality.sound.size
                    and not plan.quality.sound.size.approximate
                    else None,
                )
            )
        return root / f"ready-{uuid4().hex}.{plan.extension}"

    def before_publish(self, path: Path) -> None:
        if self.work:
            if self.is_set() and not self.saving:
                raise DownloadError(Reason.CANCELLED)
            if self.work.ready:
                output = self.work.root(path.parent) / self.work.ready.name
                if identity(output) != (self.work.ready.device, self.work.ready.inode):
                    raise DownloadError(Reason.RESUME)
            self.save(replace(self.work, publishing=path.name, publication=time.time_ns() // 1000))

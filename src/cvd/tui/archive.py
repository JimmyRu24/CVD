"""Queue snapshots and recovery. No transfers are started during load."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import UUID

from cvd.domain import Job, JobKind, JobState
from cvd.history import published
from cvd.media.checkpoint import Work, validate_part
from cvd.media.models import (
    DownloadError,
    Facts,
    Failure,
    Platform,
    Reason,
    Request,
    RequestKind,
    Resolution,
    Result,
    Size,
    Stage,
    Transport,
    Update,
)
from cvd.network import DNS, Proxy
from cvd.settings import parse_directory
from cvd.storage import QueueDB, Rows, StorageProblem
from cvd.tui.session import Item, Session
from cvd.tui.transfer import Intent, Question, Transfer, View


def snapshot(session: Session) -> Rows:
    rows: Rows = {}
    order = {item: n for n, item in enumerate(session.waiting)}
    for index, item in enumerate(session.items.values()):
        transfer = item.transfer
        recovery = item.failure.recovery if item.failure else None
        if item.view in (View.DONE, View.CANCELLED) and not recovery:
            continue
        view = item.view
        if session.draft is item:
            view = View.REVIEW
        elif view == View.PAUSING:
            view = View.PAUSED
        elif view in (View.QUEUED, View.WORK):
            view = View.HELD
        elif view == View.STOPPING:
            view = View.CANCELLED
        rows[str(item.id)] = {
            "attempt": str(transfer.attempt),
            "url": transfer.request.url,
            "audio": transfer.request.audio,
            "title": item.title,
            "folder": str(transfer.folder),
            "intent": asdict(item.intent) if item.intent else None,
            "view": view.value,
            "reason": item.failure.reason.value if item.failure else None,
            "detail": asdict(item.failure.detail) if item.failure and item.failure.detail else None,
            "recovery": str(recovery) if recovery else None,
            "copy": transfer.copy_name,
            "conflict": item.question.name if item.question else "",
            "rank": item.rank
            if view == View.HELD and item.view == View.HELD
            else order.get(item, index - len(session.items)),
            "ready": str(item.ready.path) if item.ready else None,
            "identity": item.identity,
        }
    return rows


def restored_detail(reason: Reason, data: dict[str, Any] | None) -> Failure | None:
    if not data or data.get("reason") != reason:
        return None
    # A relative Retry-After from an earlier session would no longer be accurate.
    keys = ("status", "code", "downloaded", "total", "speed", "formats", "offset")
    numbers = {k: data[k] for k in keys if type(data.get(k)) is int}
    return Failure(
        reason,
        stage=Stage(data["stage"]) if data.get("stage") else None,
        transport=Transport(data["transport"]) if data.get("transport") else None,
        platform=Platform(data["platform"]) if data.get("platform") else None,
        request_kind=RequestKind(data["request_kind"]) if data.get("request_kind") else None,
        route=Proxy(data["route"]) if data.get("route") else None,
        dns=DNS(data["dns"]) if data.get("dns") else None,
        resolution=Resolution(data["resolution"]) if data.get("resolution") else None,
        **numbers,
    )


def reconcile(folder: Path, state: dict[str, Any], work: Work | None) -> bool:
    """Check ownership before deciding whether a record may be offered again."""
    try:
        if work and work.published(folder):
            state["published"] = True
            work.cleanup(folder)
            return False
        if state["view"] == View.CANCELLED:
            if work and work.ready:
                validate_part(work.root(folder) / work.ready.name, work.ready)
                state["recovery"] = str(folder / work.name / work.ready.name)
                state["reason"] = Reason.CANCELLED.value
            if work and not work.ready:
                work.cleanup(folder)
            return bool(state["recovery"])
        if work and work.ready:
            root = work.root(folder)
            path = root / work.ready.name
            if path.parent != root:
                raise DownloadError(Reason.RESUME)
            validate_part(path, work.ready)
            state["mtime"] = path.stat().st_mtime_ns
            state.update(ready=str(path), conflict=work.target, view=View.COPY, reason=None)
        elif work:
            if (
                state["view"] == View.FAILED
                and not work.points
                and not any(work.root(folder).iterdir())
            ):
                return True
            if work.has_video and not work.can_resume:
                work.check_video(folder)
                state["view"] = View.RESTART
                state["reason"] = state.get("reason") or Reason.RESUME.value
            else:
                work.check(folder, defer_prefix=True)
        elif not folder.is_dir() and state["view"] != View.REVIEW:
            raise DownloadError(Reason.FOLDER)
    except DownloadError as exc:
        if exc.reason == Reason.FOLDER or (work and work.ready):
            state.update(view=View.FAILED, reason=exc.reason.value, ready=None)
            if work and work.ready:
                state["recovery"] = None
        else:
            state.update(view=View.RESTART, reason=Reason.RESUME.value)
    return True


class Archive:
    def __init__(self, path: Path) -> None:
        self.db = QueueDB(path)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cvd-queue")
        self.last: Rows | None = None
        self.error = False
        self.history_error = ""
        self.loaded = False
        self.tail: asyncio.Future[None] | None = None

    def load(self) -> list[tuple[str, dict[str, Any], Work | None]]:
        records = []
        for uid, state, raw in self.db.open():
            try:
                if not isinstance(uid, str) or str(UUID(uid)) != uid:
                    raise ValueError
                work = Work.load(raw) if raw is not None else None
                folder = parse_directory(state["folder"])
                if type(state["audio"]) is not bool or not isinstance(state["url"], str):
                    raise ValueError
                View(state["view"])
                keep = reconcile(folder, state, work)
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
                self.db.isolated.add(uid)
                continue
            if keep:
                records.append((uid, state, work))
            elif state.get("published") and work and work.publication and work.ready:
                # The parent may have died between rename and recording success.
                kind = JobKind.AUDIO_DOWNLOAD if state["audio"] else JobKind.VIDEO_DOWNLOAD
                result = Result(
                    folder / work.publishing,
                    work.ready.offset,
                    Job(kind, UUID(uid), JobState.COMPLETED),
                )
                event = published(
                    result,
                    work.facts or Facts(),
                    media=work.media,
                    digest=work.ready.digest,
                    utc=work.publication,
                )
                if event.history_error:
                    self.history_error = event.history_error
        return records

    def bind(self, item: Item) -> None:
        control = item.transfer.stop
        if control.commit is not None:
            return
        uid = str(item.id)

        def commit(work: Work | None) -> None:
            try:
                # Called exclusively from the media worker, never the UI thread.
                self.pool.submit(self.db.checkpoint, uid, asdict(work) if work else None).result()
            except Exception as exc:
                raise DownloadError(Reason.STORAGE) from exc

        control.commit = commit

    async def open(self, session: Session) -> str:
        loop = asyncio.get_running_loop()
        try:
            records = await loop.run_in_executor(self.pool, self.load)
            for uid, data, work in records:
                try:
                    if type(data["rank"]) is not int or not all(
                        isinstance(data[k], str) for k in ("title", "copy", "conflict")
                    ):
                        raise ValueError
                    job = Job(
                        JobKind.AUDIO_DOWNLOAD if data["audio"] else JobKind.VIDEO_DOWNLOAD,
                        UUID(uid),
                    )
                    intent = Intent(**data["intent"])
                    request = Request(data["url"], audio=data["audio"])
                    folder = parse_directory(data["folder"])
                    transfer = Transfer(
                        request,
                        folder,
                        session.deliver,
                        job=job,
                        intent=intent,
                        copy_name=data["copy"],
                    )
                    if data.get("attempt"):
                        transfer.attempt = UUID(data["attempt"])
                    transfer.stop.work = work
                    item = Item(transfer, View(data["view"]), title=data["title"], intent=intent)
                    item.rank = data["rank"]
                    if item.view == View.COPY:
                        item.question = Question(View.COPY, data["conflict"])
                    if data["reason"]:
                        reason = Reason(data["reason"])
                        item.failure = DownloadError(
                            reason,
                            Path(data["recovery"]) if data["recovery"] else None,
                            detail=restored_detail(reason, data.get("detail")),
                        )
                    if work and work.points:
                        point = work.points[-1]
                        item.update = Update(
                            Stage.AUDIO
                            if request.audio or point.name == "sound.bin"
                            else Stage.VIDEO,
                            point.offset,
                            Size(point.total) if point.total else None,
                            track=len(work.points) if len(work.media.streams) == 2 else 0,
                            other_bytes=work.points[0].total
                            if len(work.points) == 2
                            else work.sound_bytes,
                        )
                    if data["ready"]:
                        path = Path(data["ready"])
                        if work and work.ready:
                            item.ready = Result(path, work.ready.offset, job)
                            item.identity = (
                                (
                                    work.ready.device,
                                    work.ready.inode,
                                    work.ready.offset,
                                    data["mtime"],
                                )
                                if "mtime" in data
                                else None
                            )
                        elif data["identity"]:
                            identity = data["identity"]
                            item.identity = (identity[0], identity[1], identity[2], identity[3])
                            item.ready = Result(path, identity[2], job)
                except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
                    self.db.isolated.add(uid)
                    continue
                session.items[item.id] = item
            self.loaded = True
            return ""
        except Exception as exc:
            session.items.clear()
            await loop.run_in_executor(self.pool, self.db.close)
            if isinstance(exc, StorageProblem) and str(exc) in (
                "busy",
                "storage",
                "damaged",
                "newer",
            ):
                return str(exc)
            return (
                "damaged"
                if isinstance(exc, (ValueError, TypeError, KeyError, IndexError))
                else "storage"
            )

    def schedule(self, session: Session, *, force: bool = False) -> None:
        if not self.loaded:
            return
        for item in session.items.values():
            self.bind(item)
        rows = snapshot(session)
        if rows == self.last and not force:
            return
        self.last = rows
        self.tail = asyncio.get_running_loop().run_in_executor(self.pool, self.db.save, rows)

        def done(task: asyncio.Future[None]) -> None:
            if not task.cancelled() and task.exception():
                self.error = True
                session.notify()

        self.tail.add_done_callback(done)

    def cleanup(self, item: Item) -> None:
        work = item.transfer.stop.work
        if work and item.transfer.folder and not work.ready:
            self.pool.submit(work.cleanup, item.transfer.folder)

    async def reset(self, item: Item) -> None:
        await asyncio.get_running_loop().run_in_executor(
            self.pool, self.db.checkpoint, str(item.id), None
        )
        self.cleanup(item)

    async def flush(self, session: Session) -> bool:
        if not self.loaded:
            return False
        self.schedule(session, force=True)
        assert self.tail
        try:
            await self.tail
            # A failed final checkpoint may only exist in memory. Persist it
            # before acknowledging a later explicit save or retry.
            for item in tuple(session.items.values()):
                current = item.transfer.stop.work
                if (
                    current
                    and current.ready
                    and item.view == View.FAILED
                    and item.failure
                    and item.failure.reason == Reason.STORAGE
                ):
                    await asyncio.get_running_loop().run_in_executor(
                        self.pool, self.db.checkpoint, str(item.id), asdict(current)
                    )
        except Exception:
            self.error = True
            return False
        self.error = False
        return True

    async def close(self) -> None:
        await asyncio.get_running_loop().run_in_executor(self.pool, self.db.close)
        self.pool.shutdown(wait=False)

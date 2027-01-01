"""One event-loop owner of all session jobs. No widget or Textual dependencies."""

import asyncio
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, copy_context
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from cvd.tui.archive import Archive

from cvd.domain import Job, JobState
from cvd.media.files import SpaceBudget
from cvd.media.models import DownloadError, Reason, Request, Result, Stage, Update
from cvd.network import DNS, Network, Proxy
from cvd.settings import Encoder, checked_limit
from cvd.tui.transfer import ACTIVE, Deferred, Intent, Question, Transfer, View
from cvd.windows import FileStamp

TERMINAL = frozenset({View.DONE, View.CANCELLED, View.FAILED})


@dataclass(slots=True, eq=False)
class Item:
    transfer: Transfer
    view: View = View.WORK
    update: Update = field(default_factory=lambda: Update(Stage.ANALYSIS))
    question: Question | None = None
    operation: asyncio.Task[None] | None = None
    title: str = ""
    intent: Intent | None = None
    failure: DownloadError | None = None
    result: Result | None = None
    ready: Result | None = None
    identity: FileStamp | None = None
    editing: bool = False
    rank: int = 0
    auto_once: bool = False

    @property
    def saved_video(self) -> bool:
        work = self.transfer.stop.work
        return bool(work and work.has_video)

    @property
    def saved_range(self) -> int:
        work = self.transfer.stop.work
        if self.view == View.FAILED and work and work.can_resume and not work.points[-1].complete:
            return work.points[-1].offset
        return 0

    @property
    def pause_key(self) -> str:
        if self.view in (View.HELD, View.PAUSED):
            return "resume"
        if self.view == View.QUEUED or (
            self.view == View.WORK
            and self.update.resumable
            and self.update.stage in (Stage.VIDEO, Stage.AUDIO)
        ):
            return "pause"
        return ""

    @property
    def id(self) -> UUID:
        return self.transfer.job.id

    @property
    def finished(self) -> bool:
        return self.view in TERMINAL

    @property
    def cancellable(self) -> bool:
        return not self.finished and self.view not in (View.STOPPING, View.PAUSING)


class Session:
    def __init__(self, limit: int, notify: Callable[[], None]) -> None:
        self.limit = checked_limit(limit)
        self.network = Network()
        self.encoder = Encoder.AUTO
        self.notify = notify
        self.on_failure: Callable[[], None] | None = None
        self.on_result: Callable[[Result], None] | None = None
        self.items: dict[UUID, Item] = {}
        self.waiting: deque[Item] = deque()
        self.active: set[Item] = set()
        self.draft: Item | None = None
        self.closing = False
        self.archive: Archive | None = None
        self.space = SpaceBudget()
        self.context: Context | None = None
        # Ten slots plus one interactive analysis, independent of CPU count.
        self.pool = ThreadPoolExecutor(max_workers=11, thread_name_prefix="cvd-transfer")
        self.releasing: asyncio.Task[None] | None = None

    @property
    def pending(self) -> int:
        return sum(not item.finished for item in self.items.values())

    def running(self) -> list[Job]:
        return [
            replace(i.transfer.job, state=JobState.RUNNING)
            for i in self.active
            if i.update.stage in ACTIVE
        ]

    def set_limit(self, value: int) -> None:
        self.limit = checked_limit(value)
        self.dispatch()

    def analyse(
        self,
        request: Request,
        folder: Path | None,
        review: Item | None = None,
        *,
        auto_once: bool = False,
    ) -> Item:
        if self.closing or self.draft or (review and review.view != View.REVIEW):
            raise RuntimeError("Interactive analysis already in use or unavailable")
        transfer = Transfer(
            request, folder, self.deliver, job=review.transfer.job if review else None
        )
        item = review or Item(transfer)
        item.transfer = transfer
        item.auto_once = auto_once
        item.editing = False
        item.view = View.WORK
        item.update = Update(Stage.ANALYSIS)
        item.question = item.failure = None
        self.draft = item
        self.launch(item)
        return item

    def launch(self, item: Item) -> None:
        network = self.network
        if item.auto_once and network.mode == Proxy.DIRECT:
            network = replace(network, dns=DNS.AUTO)
        item.transfer.request = replace(
            item.transfer.request, network=network, encoder=self.encoder
        )
        context = self.context.copy() if self.context else copy_context()
        item.operation = asyncio.create_task(self.execute(item, item.transfer), context=context)

    def deliver(self, transfer: Transfer, event: Question | Update) -> None:
        item = self.items.get(transfer.job.id) or self.draft
        if (
            not item
            or item.transfer.attempt != transfer.attempt
            or not item.operation
            or self.closing
            or transfer.stop.is_set()
        ):
            if isinstance(event, Question):
                transfer.stop.set()
            return
        if isinstance(event, Update):
            if event.stage in (Stage.DONE, Stage.CANCELLED, Stage.FAILED):
                return
            item.update = event
        elif event.view == View.ADMIT:
            assert self.draft is item and transfer.media and transfer.intent
            item.intent = transfer.intent
            item.title = transfer.media.title
            self.items[item.id] = item
            self.draft = None
            if len(self.active) < self.limit and not self.waiting:
                self.active.add(item)
                item.update = Update(Stage.PREPARE)
            else:
                event.deferred = True
                self.releasing = item.operation
                item.view = View.QUEUED
                self.waiting.append(item)
            self.changed()
            if not self.archive:
                event.ready.set()
            elif self.archive.tail is None:
                event.storage_failed = True
                event.ready.set()
            else:

                def admit(write: asyncio.Future[None]) -> None:
                    event.storage_failed = write.cancelled() or write.exception() is not None
                    event.ready.set()

                self.archive.tail.add_done_callback(admit)
            return
        else:
            item.question = event
            item.view = event.view
        self.changed()

    def flush(self) -> None:
        dirty = False
        for item in self.active:
            update = item.transfer.take()
            if update and update.stage == item.update.stage and item.view == View.WORK:
                item.update = update
                dirty = True
        if dirty:
            self.notify()

    def changed(self) -> None:
        if self.archive and not self.closing:
            self.archive.schedule(self)
        self.notify()

    async def confirm_pause(self, item: Item) -> None:
        work = item.transfer.stop.work
        try:
            if not work and item.update.stage in (Stage.VIDEO, Stage.AUDIO):
                raise DownloadError(Reason.RESUME)
            if work and item.transfer.folder:
                await asyncio.to_thread(work.check, item.transfer.folder)
                point = work.points[-1]
                item.update = replace(item.update, downloaded=point.offset, speed=None, eta=None)
            if self.archive and not await self.archive.flush(self):
                raise DownloadError(Reason.STORAGE)
            item.view = View.PAUSED
        except DownloadError as exc:
            item.view = View.RESTART if exc.reason == Reason.RESUME else View.FAILED
            item.failure = DownloadError(exc.reason)
        item.operation = None
        self.dispatch()

    def toggle(self, item: Item) -> None:
        if self.closing or self.items.get(item.id) is not item:
            return
        if item.pause_key == "resume":
            self.enqueue(item, item.transfer.copy_name)
        elif item.pause_key == "pause":
            if item in self.waiting:
                self.waiting.remove(item)
            item.view = View.PAUSING
            if item.operation:
                item.transfer.stop.pausing = True
                item.transfer.stop.set()
            else:
                item.operation = asyncio.create_task(self.confirm_pause(item))
            self.changed()

    def can_restart(self, item: Item) -> bool:
        return not self.closing and item.view == View.RESTART and self.items.get(item.id) is item

    async def restart(self, item: Item) -> None:
        if self.can_restart(item):
            control = item.transfer.stop
            if self.archive:
                try:
                    await self.archive.reset(item)
                except Exception:
                    item.failure = DownloadError(Reason.STORAGE)
                    self.archive.error = True
                    item.view = View.FAILED
                    self.notify()
                    return
            if not self.can_restart(item):
                return
            control.work = None
            self.enqueue(item)

    def continue_available(self) -> None:
        for i in sorted(self.items.values(), key=lambda i: i.rank):
            if i.view == View.HELD:
                self.toggle(i)

    def answer(self, item: Item, prompt: Question, index: int) -> None:
        if self.closing or item.question is not prompt or item.view != prompt.view:
            return
        item.question = None
        if prompt.view == View.COPY:
            if index == 1:
                self.enqueue(item, prompt.name)
            else:
                self.cancel(item)
            return
        item.view = View.WORK
        prompt.index = index
        prompt.ready.set()
        self.changed()

    def restart_sound(self, item: Item) -> None:
        if self.can_restart(item) and item.saved_video:
            self.enqueue(item, item.transfer.copy_name, retry=True, restart_sound=True)

    def retry(self, item: Item, *, auto_once: bool = False) -> None:
        if item.view == View.FAILED and self.items.get(item.id) is item and not self.closing:
            work = item.transfer.stop.work
            if work and not work.ready and work.points and not work.can_resume:
                item.view = View.RESTART
                self.changed()
                return
            self.enqueue(item, item.transfer.copy_name, retry=True, auto_once=auto_once)

    def enqueue(
        self,
        item: Item,
        copy_name: str = "",
        *,
        retry: bool = False,
        restart_sound: bool = False,
        auto_once: bool = False,
    ) -> None:
        old = item.transfer
        assert item.intent and not item.operation
        item.transfer = Transfer(
            old.request,
            old.folder,
            self.deliver,
            job=old.job,
            intent=item.intent,
            copy_name=copy_name,
        )
        item.transfer.stop.work = old.stop.work
        item.transfer.stop.retry = retry
        item.transfer.stop.restart_sound = restart_sound
        item.auto_once = auto_once
        item.view = View.QUEUED
        item.question = item.failure = item.result = None
        if not old.stop.work:
            item.update = Update(Stage.PREPARE)
        self.waiting.append(item)
        self.dispatch()

    def dispatch(self) -> None:
        while not self.closing and self.waiting and len(self.active) < self.limit:
            item = self.waiting[0]
            if item.operation:
                # The submitted analysis is still unwinding its process context.
                break
            self.waiting.popleft()
            self.active.add(item)
            item.update = Update(Stage.PREPARE)
            item.view = View.WORK
            self.launch(item)
        self.changed()

    def cancel(self, item: Item, *, edit: bool = False) -> None:
        if not item.cancellable:
            return
        if item in self.waiting:
            self.waiting.remove(item)
        item.transfer.stop.set()
        item.editing = edit
        item.question = None
        if item.operation:
            item.view = View.STOPPING
        else:
            if self.archive and not item.ready:
                self.archive.cleanup(item)
            item.view = View.CANCELLED
            item.failure = DownloadError(Reason.CANCELLED, item.ready.path if item.ready else None)
        self.dispatch()

    def discard(self, item: Item) -> None:
        if item.finished and self.items.get(item.id) is item:
            if self.archive and item.view == View.FAILED:
                self.archive.cleanup(item)
            del self.items[item.id]
            self.changed()

    async def execute(self, item: Item, transfer: Transfer) -> None:
        error: DownloadError | None = None
        result: Result | None = None
        try:
            if self.draft is item and self.releasing:
                await self.releasing
            if self.closing or transfer.stop.is_set():
                raise DownloadError(Reason.CANCELLED)
            if self.archive and self.archive.error and not await self.archive.flush(self):
                raise DownloadError(Reason.STORAGE)
            if self.closing or transfer.stop.is_set():
                raise DownloadError(Reason.CANCELLED)
            transfer.stop.space = self.space
            loop = asyncio.get_running_loop()
            if item.ready:
                result = await loop.run_in_executor(
                    self.pool, transfer.publish_copy, item.ready, item.identity
                )
            else:
                # Propagate the app context to callbacks, as asyncio.to_thread does.
                result = await loop.run_in_executor(self.pool, copy_context().run, transfer.run)
        except Deferred:
            pass
        except DownloadError as exc:
            error = DownloadError(exc.reason, exc.recovery, detail=exc.detail)
        except Exception:
            error = DownloadError(Reason.WORKER, item.ready.path if item.ready else None)
        if item.transfer is not transfer:
            return
        interactive = self.draft is item
        if interactive:
            self.draft = None
        self.active.discard(item)
        if self.releasing is item.operation:
            self.releasing = None
        item.operation = None
        item.question = None
        # A detached row only needs its intent and title, never the source catalogue.
        transfer.media = None
        transfer.choices = ()
        transfer.choice = None
        transfer.plan = None
        if result:
            item.result = result
            item.ready = None
            item.failure = None
            item.view = View.DONE
            if self.on_result:
                self.on_result(result)
        elif error and error.reason == Reason.STORAGE:
            if item in self.waiting:
                self.waiting.remove(item)
            if self.archive:
                self.archive.error = True
            item.failure = error
            item.view = View.FAILED
        elif transfer.stop.pausing:
            item.view = View.PAUSING
            item.operation = asyncio.create_task(self.confirm_pause(item))
            self.dispatch()
            return
        elif transfer.stop.saving and transfer.stop.is_set():
            work = transfer.stop.work
            item.view = View.HELD if not work or work.can_resume else View.RESTART
            item.rank = list(self.items).index(item.id) - len(self.items)
        elif error and error.reason == Reason.RESUME:
            work = transfer.stop.work
            item.view = View.FAILED if work and work.ready else View.RESTART
            item.failure = error
        elif transfer.stop.is_set() or (error and error.reason == Reason.CANCELLED):
            recovery = error.recovery if error else None
            work = transfer.stop.work
            if work and work.ready and transfer.folder:
                recovery = transfer.folder / work.name / work.ready.name
            if item.ready:
                recovery = item.ready.path
            item.failure = DownloadError(Reason.CANCELLED, recovery)
            item.view = View.CANCELLED
            if item.editing and not recovery:
                item.view = View.REVIEW if item.id in self.items else View.ENTRY
        elif error and error.reason == Reason.DUPLICATE and transfer.conflict:
            item.ready = transfer.ready_file
            item.identity = transfer.identity
            item.view = View.COPY
            item.question = Question(View.COPY, transfer.conflict)
        elif (
            error
            and not interactive
            and error.reason in (Reason.QUALITY, Reason.NO_VIDEO, Reason.NO_AUDIO)
        ):
            item.view = View.RESTART if transfer.stop.work else View.REVIEW
        elif error:
            item.failure = error
            item.view = View.FAILED
        elif item.view == View.QUEUED:
            old = transfer
            item.transfer = Transfer(
                old.request, old.folder, self.deliver, job=old.job, intent=item.intent
            )
        if item.view is View.FAILED and self.on_failure:
            self.on_failure()
        self.dispatch()

    async def save_exit(self) -> bool:
        self.closing = True
        if self.draft:
            self.cancel(self.draft, edit=True)
        for item in self.active:
            if item.view == View.WORK:
                item.transfer.stop.saving = True
                if item.update.stage not in (Stage.ENCODE, Stage.MERGE, Stage.VERIFY):
                    item.transfer.stop.set()
        jobs = set(self.items.values())
        if self.draft:
            jobs.add(self.draft)
        while tasks := [i.operation for i in jobs if i.operation]:
            await asyncio.gather(*tasks)
        if self.archive and self.archive.loaded and not await self.archive.flush(self):
            self.closing = False
            self.notify()
            return False
        return True

    async def shutdown(self) -> None:
        self.closing = True
        if self.archive:
            await self.save_exit()
            self.closing = True
            self.pool.shutdown(wait=False)
            return
        items = set(self.items.values())
        if self.draft:
            items.add(self.draft)
        self.waiting.clear()
        for item in items:
            if item.cancellable:
                self.cancel(item)
        await asyncio.gather(*(i.operation for i in items if i.operation))
        self.pool.shutdown(wait=False)

"""One local conversion screen. No upload, transfer slot or persistent queue row."""

import asyncio
from dataclasses import replace
from enum import StrEnum, auto
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, cast

from textual import events, on
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.content import Content
from textual.widget import Widget
from textual.widgets import Input

from cvd import folders, windows
from cvd.domain import Job, JobKind, JobState
from cvd.media import conversion
from cvd.media.conversion import Decision, Tick
from cvd.media.conversion_plan import Operation, Recipe, recipes
from cvd.media.local import Source
from cvd.media.models import DownloadError, Failure, Reason, Result, Stage
from cvd.tui.sections import Section
from cvd.tui.widgets import Shortcuts, cancel_key

if TYPE_CHECKING:
    from cvd.tui import CvdApp


class Step(StrEnum):
    PICKER = auto()
    MANUAL = auto()
    PROBE = auto()
    TRACK = auto()
    OPTIONS = auto()
    RATE = auto()
    REVIEW = auto()
    PROCESSING = auto()
    CANCEL = auto()
    STOPPING = auto()
    LARGER = auto()
    DUPLICATE = auto()
    DONE = auto()
    FAILED = auto()
    CANCELLED = auto()


class PathInput(Input):
    def action_paste(self) -> None:
        try:
            self.replace(windows.clipboard().strip(), *self.selection)
        except (ValueError, OSError):
            self.app.bell()


class ConversionBody(Widget, can_focus=True, inherit_bindings=False):
    def render(self) -> Content:
        from cvd.tui.converter_view import draw

        return draw(cast(ConversionPanel, self.parent), *self.size)


class ConversionPanel(Vertical):
    def __init__(self, section: Section) -> None:
        super().__init__()
        self.operation = Operation(section.value)
        self.step = Step.PICKER
        self.editor = PathInput(select_on_focus=False)
        self.body = ConversionBody()
        self.index = self.page_offset = self.track = self.selected_option = 0
        self.source: Source | None = None
        self.plan: Recipe | None = None
        self.options: list[Recipe] = []
        self.rates: list[Recipe] = []
        self.result: Result | None = None
        self.stamp: windows.FileStamp | None = None
        self.note = ""
        self.error = ""
        self.detail: Failure | None = None
        self.recovery: Path | None = None
        self.target = ""
        self.size_out = 0
        self.tick = Tick(Stage.PREPARE)
        self.stop = Event()
        self.operation_task: asyncio.Task[None] | None = None
        self.answer: asyncio.Future[bool] | None = None
        self.job: Job | None = None
        self.leaving = False

    @property
    def cvd(self) -> "CvdApp":
        return cast("CvdApp", self.app)

    def compose(self) -> ComposeResult:
        yield self.body
        yield self.editor

    def on_mount(self) -> None:
        self.cvd.conversion = self
        self.pick()

    async def on_unmount(self) -> None:
        await self.shutdown()
        if self.cvd.conversion is self:
            self.cvd.conversion = None

    async def shutdown(self) -> None:
        self.leaving = True
        self.stop.set()
        if self.answer and not self.answer.done():
            self.answer.set_result(False)
        if self.operation_task and self.operation_task != asyncio.current_task():
            await self.operation_task

    def focus_control(self) -> None:
        (self.editor if self.step == Step.MANUAL else self.body).focus(scroll_visible=False)

    def redraw(self) -> None:
        if self.is_attached and not self.leaving:
            self.cvd.wake_logo()
            self.body.refresh()
            for bar in self.screen.query(Shortcuts):
                bar.refresh()

    def switch(self, step: Step, index: int = 0) -> None:
        self.step = step
        self.index = index
        self.page_offset = 0
        self.note = ""
        if not self.leaving:
            self.set_class(step == Step.MANUAL, "manual")
            self.focus_control()
            self.redraw()

    def pick(self) -> None:
        self.source = self.plan = self.result = None
        self.stop = Event()
        self.error = ""
        self.recovery = None
        self.detail = None
        self.track = self.selected_option = 0
        self.tick = Tick(Stage.PREPARE)
        self.switch(Step.PICKER)
        self.operation_task = asyncio.create_task(self.load())

    async def load(self, raw: str | None = None) -> None:
        if raw is None:
            try:
                raw = await asyncio.to_thread(
                    folders.choose_file, self.cvd.t("convert.picker"), self.stop
                )
            except (OSError, EOFError, DownloadError, RuntimeError):
                if not self.leaving:
                    self.switch(Step.MANUAL)
                return
            if self.leaving:
                return
            if not raw:
                self.app.pop_screen()
                return
        self.switch(Step.PROBE)
        try:
            self.source = await asyncio.to_thread(conversion.analyze, raw, self.stop)
            if self.leaving:
                return
            clip = self.source.clip
            if self.operation == Operation.AUDIO_FORMAT and clip.video:
                self.fail("convert.audio_only")
            elif len(clip.audio) > 1 and self.operation in (
                Operation.EXTRACT,
                Operation.AUDIO_FORMAT,
            ):
                self.switch(Step.TRACK)
            else:
                self.prepare()
        except DownloadError as exc:
            self.detail = exc.detail
            if exc.reason == Reason.CANCELLED:
                self.switch(Step.CANCELLED)
                return
            self.fail(
                "convert." + exc.reason.value
                if exc.reason in (Reason.INVALID, Reason.NO_VIDEO)
                else "reason." + exc.reason.value
            )

    def fail(self, key: str) -> None:
        self.error = key
        self.switch(Step.FAILED)
        self.cvd.failed()

    def prepare(self) -> None:
        assert self.source
        try:
            plans = [
                replace(r, preference=self.cvd.settings.encoder)
                for r in recipes(self.source, self.operation, self.track)
            ]
        except DownloadError as exc:
            self.fail(
                "convert.no_video"
                if exc.reason == Reason.NO_VIDEO
                else "reason." + exc.reason.value
            )
            return
        if not plans:
            self.fail(
                "convert.small" if self.operation == Operation.RESOLUTION else "convert.unsupported"
            )
            return
        self.rates = [r for r in plans if r.bitrate]
        self.options = [r for r in plans if not r.bitrate or r == self.rates[0]]
        self.selected_option = int(self.operation == Operation.COMPRESS and len(self.options) > 1)
        self.switch(Step.OPTIONS, self.selected_option)

    def actions(self) -> tuple[str, ...]:
        if self.step == Step.TRACK and self.source:
            return ("track",) * len(self.source.clip.audio)
        if self.step == Step.OPTIONS:
            return ("option",) * len(self.options)
        if self.step == Step.RATE:
            return ("rate",) * len(self.rates)
        return {
            Step.REVIEW: ("ui.cancel", "convert.start")
            if self.plan and self.plan.warnings
            else ("convert.start", "ui.cancel"),
            Step.DUPLICATE: ("ui.cancel", "convert.save_copy"),
            Step.LARGER: ("convert.discard", "convert.save_copy"),
            Step.CANCEL: ("convert.stay", "convert.stop"),
            Step.DONE: ("flow.open", "flow.folder", "convert.again", "flow.menu"),
            Step.FAILED: ("convert.choose", "flow.menu"),
            Step.CANCELLED: ("convert.choose", "flow.menu"),
        }.get(self.step, ())

    def back(self) -> None:
        if self.step == Step.PROCESSING:
            self.switch(Step.CANCEL)
        elif self.step == Step.CANCEL:
            self.switch(Step.PROCESSING)
        elif self.step in (Step.LARGER, Step.DUPLICATE):
            self.reply(False)
        elif self.step == Step.REVIEW and self.plan and self.plan.bitrate:
            self.switch(Step.RATE, self.rates.index(self.plan))
        elif self.step in (Step.REVIEW, Step.RATE):
            self.switch(Step.OPTIONS, self.selected_option)
        elif (
            self.step == Step.OPTIONS
            and self.source
            and len(self.source.clip.audio) > 1
            and self.operation in (Operation.AUDIO_FORMAT, Operation.EXTRACT)
        ):
            self.switch(Step.TRACK, self.track)
        elif self.step != Step.STOPPING:
            self.leaving = True
            self.stop.set()
            self.app.pop_screen()

    def reply(self, value: bool) -> None:
        if self.answer and not self.answer.done():
            self.answer.set_result(value)
            self.switch(Step.PROCESSING if value else Step.STOPPING)

    def activity(self, active: bool) -> None:
        if not self.leaving:
            self.cvd.local_job = self.job if active else None
            self.cvd.refresh_jobs()

    def progress(self, tick: Tick) -> None:
        if not self.leaving and not self.stop.is_set():
            self.tick = tick
            self.activity(True)
            self.redraw()

    async def decide(self, reason: Decision, path: Path, size: int) -> bool:
        if self.leaving or self.stop.is_set():
            return False
        self.activity(False)
        self.answer = asyncio.get_running_loop().create_future()
        self.size_out = size
        self.target = path.name
        self.switch(Step(reason.value))
        return await self.answer

    async def run_conversion(self) -> None:
        loop = asyncio.get_running_loop()
        assert self.plan and self.job
        folder = self.cvd.settings.download_directory
        if not folder:
            self.fail("reason.folder")
            return

        def ask(reason: Decision, path: Path, size: int) -> bool:
            return asyncio.run_coroutine_threadsafe(self.decide(reason, path, size), loop).result()

        def notify(tick: Tick) -> None:
            loop.call_soon_threadsafe(self.progress, tick)

        try:
            self.result = await asyncio.to_thread(
                conversion.convert,
                self.plan,
                folder,
                self.job,
                self.stop,
                notify,
                ask,
                space=self.cvd.session.space,
            )
            self.stamp = await asyncio.to_thread(windows.stamp, self.result)
            self.size_out = self.result.size
            self.cvd.history_changed(self.result)
            self.switch(Step.DONE)
        except DownloadError as exc:
            self.recovery = exc.recovery
            self.detail = exc.detail
            if exc.reason == Reason.CANCELLED:
                self.switch(Step.CANCELLED)
            elif exc.reason == Reason.INVALID:
                self.fail(
                    "convert.verify_error" if self.tick.stage == Stage.VERIFY else "convert.invalid"
                )
            else:
                self.fail("reason." + exc.reason.value)
        except Exception:
            self.fail("reason.worker")
        finally:
            self.cvd.local_job = None
            self.cvd.refresh_jobs()

    async def select(self, action: str) -> None:
        if action == "track":
            self.track = self.index
            self.prepare()
        elif action in ("option", "rate"):
            if action == "option":
                self.selected_option = self.index
                self.plan = self.options[self.index]
                if self.plan.bitrate:
                    self.switch(Step.RATE)
                    return
            else:
                self.plan = self.rates[self.index]
            self.switch(Step.REVIEW)
        elif self.step in (Step.DUPLICATE, Step.LARGER):
            self.reply(self.index == 1)
        elif action == "convert.start":
            self.job = Job(JobKind.CONVERSION, state=JobState.RUNNING)
            self.switch(Step.PROCESSING)
            self.operation_task = asyncio.create_task(self.run_conversion())
        elif action == "convert.stop":
            self.stop.set()
            self.switch(Step.STOPPING)
        elif action == "flow.menu":
            self.cvd.show_home()
        elif action == "convert.choose":
            self.pick()
        elif action == "convert.again":
            self.app.pop_screen()
        elif action in ("flow.open", "flow.folder") and self.result:
            try:
                if not await asyncio.to_thread(
                    windows.open_result, self.result, self.stamp, action == "flow.folder"
                ):
                    self.note = "flow.missing"
            except (OSError, ValueError):
                self.note = "flow.open_error"
        else:
            self.back()

    @on(Input.Submitted)
    def enter_path(self, event: Input.Submitted) -> None:
        event.stop()
        if self.step == Step.MANUAL:
            self.switch(Step.PROBE)
            self.operation_task = asyncio.create_task(self.load(event.value))

    async def on_key(self, event: events.Key) -> None:
        if self.step == Step.MANUAL or self.screen.has_class("tiny") or self.leaving:
            return
        key = event.key.lower()
        actions = self.actions()
        if cancel_key(event) and self.step == Step.PROCESSING:
            self.switch(Step.CANCEL)
        elif key in ("up", "down", "home", "end") and actions:
            self.index = {"up": self.index - 1, "down": self.index + 1, "home": 0, "end": -1}[
                key
            ] % len(actions)
        elif key == "enter" and actions:
            await self.select(actions[self.index])
        elif key in ("pageup", "pagedown"):
            self.page_offset = max(0, self.page_offset + (1 if key == "pagedown" else -1))
        else:
            return
        event.stop()
        self.redraw()

    def shortcuts(self, width: int) -> Content:
        from cvd.tui.converter_view import hints

        return hints(self, width)
